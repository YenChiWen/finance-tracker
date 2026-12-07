import datetime as dt

import pytest

from app.services import accounts as account_svc
from app.services import loans
from app.services import properties
from app.services import reports as report_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

D0 = dt.date(2024, 1, 15)


def new_loan(db, user, **kw):
    base = dict(kind="credit", direction="borrow", name="信貸", counterparty="國泰", date=D0, principal="1000000",
                paid_before="", rate="2.4", term_months="240", grace_months="", method="annuity", pay_day="",
                account_id="", pay_account_id="", property_id="", note="")
    base.update(kw)
    return loans.create(db, user.id, **base)


def test_annuity_split_and_schedule(db, user):
    loan = new_loan(db, user)
    st = loans.state_of(loan, D0)
    principal, interest = st.next_split()
    assert interest == 2000  # 1,000,000 × 2.4% ÷ 12
    assert 5245 <= principal + interest <= 5256  # 本息平均攤還
    rows = st.schedule()
    assert len(rows) == 240 and rows[-1].balance == 0
    assert rows[0].interest > rows[-1].interest  # 利息越繳越少


def test_principal_method_and_grace(db, user):
    loan = new_loan(db, user, method="principal", term_months="100", rate="0", grace_months="")
    assert loans.state_of(loan, D0).next_split() == (10000, 0)
    loan2 = new_loan(db, user, name="寬限", grace_months="24")
    st = loans.state_of(loan2, D0)
    assert st.in_grace and st.next_split() == (0, 2000)
    assert all(r.principal == 0 for r in st.schedule()[:23])


def test_borrow_flows_and_interest_is_expense(db, user, bank):
    loan = new_loan(db, user, account_id=bank.id, principal="100000", term_months="12")
    assert account_svc.balances(db, user.id)[bank.id] == 10_000 + 100_000
    loans.add_payment(db, user.id, loan.id, date=dt.date(2024, 2, 15), principal="8000", interest="200",
                      fee="50", account_id=bank.id)
    assert account_svc.balances(db, user.id)[bank.id] == 110_000 - 8_250
    assert loans.state_of(loan).balance == 92_000
    feb = report_svc.monthly(db, user.id, 2024, 2)
    assert feb.expense_total == 250
    assert [(l.category.name, l.amount) for l in feb.expense_lines] == [("貸款利息", 250)]
    year = report_svc.yearly(db, user.id, 2024)
    assert next(r for r in year.expense_rows if r.label == "貸款利息").months[1] == 250
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 2, 29))
    group = next(g for g in bs.liabilities if g.label == "貸款")
    assert group.subtotal == [100_000, 92_000]


def test_existing_loan_does_not_touch_accounts(db, user, bank):
    loan = new_loan(db, user, principal="500000", paid_before="120000")
    assert account_svc.balances(db, user.id)[bank.id] == 10_000
    assert loans.state_of(loan).balance == 380_000


def test_cannot_overpay(db, user, bank):
    loan = new_loan(db, user, principal="10000", term_months="")
    with pytest.raises(ServiceError, match="超過"):
        loans.add_payment(db, user.id, loan.id, date=dt.date(2024, 2, 1), principal="10001", account_id=bank.id)
    loans.add_payment(db, user.id, loan.id, date=dt.date(2024, 2, 1), principal="10000", account_id=bank.id)
    assert loans.state_of(loan).is_closed
    assert loans.overview(db, user.id, dt.date(2024, 3, 1)).closed


def test_lend_is_asset_and_interest_is_income(db, user, bank):
    loan = new_loan(db, user, kind="credit", direction="lend", name="借小明", principal="5000", rate="",
                    term_months="", method="free", account_id=bank.id)
    assert loan.kind == "personal"  # 借出一律是個人借貸
    assert account_svc.balances(db, user.id)[bank.id] == 5_000
    loans.add_payment(db, user.id, loan.id, date=dt.date(2024, 3, 1), principal="2000", interest="100",
                      account_id=bank.id)
    assert account_svc.balances(db, user.id)[bank.id] == 7_100
    mar = report_svc.monthly(db, user.id, 2024, 3)
    assert mar.income_total == 100 and mar.expense_total == 0
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 3, 31))
    assert next(g for g in bs.assets if g.label == "借出款項").subtotal[-1] == 3_000


def test_property_purchase_value_sale_and_mortgage(db, user, bank):
    account_svc.update(db, user.id, bank.id, opening_balance=3_000_000)
    home = properties.create(db, user.id, name="家", kind="home", address="", date=D0, price="8000000",
                             costs="200000", pay_account_id=bank.id, note="")
    new_loan(db, user, kind="mortgage", name="房貸", principal="6000000", account_id=bank.id,
             property_id=home.id, term_months="360")
    assert account_svc.balances(db, user.id)[bank.id] == 3_000_000 + 6_000_000 - 8_200_000
    properties.set_value(db, user.id, home.id, date=dt.date(2024, 6, 1), value="9000000")
    st = properties.state_of(db, home, dt.date(2024, 7, 1))
    assert st.value == 9_000_000 and st.unrealized == 800_000
    assert st.loan_balance == 6_000_000 and st.equity == 3_000_000 and round(st.ltv, 1) == 66.7
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 7, 31))
    assert next(g for g in bs.assets if g.label == "不動產").subtotal[0] == 8_000_000
    assert next(g for g in bs.assets if g.label == "不動產").subtotal[-1] == 9_000_000
    assert report_svc.monthly(db, user.id, 2024, 1).expense_total == 0  # 買房不是支出

    properties.sell(db, user.id, home.id, date=dt.date(2024, 8, 1), price="9500000", costs="300000",
                    account_id=bank.id)
    st = properties.state_of(db, home, dt.date(2024, 9, 1))
    assert st.value is None and st.realized == 9_200_000 - 8_200_000
    assert account_svc.balances(db, user.id)[bank.id] == 800_000 + 9_200_000


def test_account_in_use_cannot_be_deleted(db, user, bank):
    new_loan(db, user, account_id=bank.id)
    with pytest.raises(ServiceError):
        account_svc.delete(db, user.id, bank.id)


def test_pages(logged_in, db, user, bank):
    assert "我借的錢" in logged_in.get("/loans").text
    assert "借款撥入" in logged_in.get("/loans/new", headers={"HX-Request": "true"}).text
    r = logged_in.post("/loans", headers={"HX-Request": "true"}, data={
        "kind": "credit", "direction": "borrow", "name": "信貸", "date": "2024-01-15", "principal": "300000",
        "rate": "3", "term_months": "84", "method": "annuity", "account_id": str(bank.id),
    })
    loan_id = int(r.headers["HX-Redirect"].rsplit("/", 1)[1])
    page = logged_in.get(f"/loans/{loan_id}").text
    assert "300,000" in page and "之後每期試算" in page
    sheet = logged_in.get(f"/loans/{loan_id}/pay", headers={"HX-Request": "true"}).text
    assert 'value="750"' in sheet  # 300,000 × 3% ÷ 12
    r = logged_in.post(f"/loans/{loan_id}/pay", headers={"HX-Request": "true"},
                       data={"date": "2024-02-15", "principal": "3214", "interest": "750", "account_id": str(bank.id)})
    assert r.headers["HX-Redirect"] == f"/loans/{loan_id}"
    assert "296,786" in logged_in.get("/loans").text
    assert logged_in.get(f"/loans/{loan_id}/edit").status_code == 200  # 沒有 JavaScript 時整頁顯示

    assert "新增" in logged_in.get("/properties").text
    r = logged_in.post("/properties", headers={"HX-Request": "true"}, data={
        "name": "家", "kind": "home", "date": "2024-01-01", "price": "5000000", "existing": "1"})
    pid = int(r.headers["HX-Redirect"].rsplit("/", 1)[1])
    logged_in.post(f"/properties/{pid}/value", data={"date": "2024-05-01", "value": "5500000"})
    page = logged_in.get(f"/properties/{pid}").text
    assert "5,500,000" in page and "+500,000" in page
    assert "/properties" in logged_in.get("/settings").text
