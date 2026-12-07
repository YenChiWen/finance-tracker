"""現金流量表的「財務與投資活動」與 Excel 匯出。"""

import datetime as dt
import io

from openpyxl import load_workbook

from app.models import AccountType, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import loans, reports, stocks
from app.services import transactions as tx_svc
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

NOV = (dt.date(2026, 11, 1), dt.date(2026, 11, 30))


def _setup(db, user):
    bank = account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=500_000,
                              opening_date=dt.date(2026, 1, 1), use_stock=True)
    house = account_svc.create(db, user.id, "房子", AccountType.PROPERTY, opening_balance=0,
                               opening_date=dt.date(2026, 1, 1))
    food = category_svc.get_or_create_path(db, user.id, "expense", "飲食")
    tx_svc.create(db, user.id, date=dt.date(2026, 11, 3), type_=TxType.EXPENSE, amount=1_000,
                  account_id=bank.id, category_id=food.id)
    # 轉到非現金帳戶 → 落在「其他」
    tx_svc.create(db, user.id, date=dt.date(2026, 11, 4), type_=TxType.TRANSFER, amount=7_000,
                  account_id=bank.id, to_account_id=house.id)
    loan = loans.create(db, user.id, kind="credit", direction="borrow", name="信貸", counterparty="",
                        date=dt.date(2026, 11, 2), principal="100000", paid_before="", rate="3",
                        term_months="12", grace_months="", method="annuity", pay_day="", account_id=bank.id,
                        pay_account_id=bank.id, property_id="", note="")
    loans.add_payment(db, user.id, loan.id, date=dt.date(2026, 11, 20), principal=8_000, interest=250,
                      account_id=bank.id)
    stocks.create(db, user.id, kind="buy", date=dt.date(2026, 11, 10), account_id=bank.id, symbol="2330",
                  name="台積電", shares="10", price="1000", fee="", tax="", amount="10000", note="")
    return bank


def test_activities_reconcile_with_cash(db, user):
    _setup(db, user)
    rep = reports.monthly(db, user.id, 2026, 11)
    assert rep.net == -1_250  # 餐費 + 貸款利息；本金不算支出
    cf = reports.activities(db, user.id, *NOV, rep.net)
    by = {l.label: l.amount for l in cf.lines}
    assert by["貸款：借入／還本金"] == 100_000 - 8_000
    assert by["股票：買進／賣出"] == -10_020  # 含最低手續費 20
    assert by["其他（轉到非現金帳戶、餘額調整等）"] == -7_000
    assert cf.cash_change == rep.net + cf.total == 100_000 - 8_250 - 10_020 - 1_000 - 7_000


def test_opening_balance_line(db, user):
    account_svc.create(db, user.id, "錢包", AccountType.CASH, opening_balance=3_000,
                       opening_date=dt.date(2026, 11, 5))
    cf = reports.activities(db, user.id, *NOV, 0)
    assert [(l.label, l.amount) for l in cf.lines] == [("帳戶開始記帳時的期初餘額", 3_000)]
    assert cf.cash_change == 3_000


def test_reports_pages_and_summary_hint(logged_in, db, user):  # noqa: F811
    _setup(db, user)
    r = logged_in.get("/reports/monthly?month=2026-11")
    assert "財務與投資活動" in r.text and "帳戶現金實際增減" in r.text
    r = logged_in.get("/reports/yearly?year=2026")
    assert "帳戶現金實際增減" in r.text
    r = logged_in.get("/transactions?month=2026-11")
    assert "日常支出" in r.text and "貸款／質押利息" in r.text
    r = logged_in.get("/accounts")
    assert "帳戶合計" in r.text and "淨資產" not in r.text


def test_balance_group_dash_before_start(db, user):
    account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=1, opening_date=dt.date(2026, 3, 1))
    account_svc.create(db, user.id, "街口", AccountType.STORED_VALUE, opening_balance=1, opening_date=dt.date(2026, 6, 1))
    account_svc.create(db, user.id, "錢包", AccountType.CASH, opening_balance=1, opening_date=dt.date(2026, 6, 1))
    bs = reports.balance_sheet(db, user.id, 2026, dt.date(2026, 11, 20))
    assert all(g.label != "現金" for g in bs.assets)  # 現金不列入資產負債表
    cash = next(g for g in bs.assets if g.label == "電子支付／儲值")
    assert cash.started[:5] == [False] * 5 and cash.started[5]


def test_export_xlsx(logged_in, db, user):  # noqa: F811
    _setup(db, user)
    r = logged_in.get("/reports/export.xlsx?year=2026")
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["現金流量表", "資產負債表"]
    labels = [c.value for c in wb["現金流量表"]["A"]]
    assert "帳戶現金實際增減" in labels and "收支淨額" in labels


def test_untracked_wallet_counts_withdrawals_as_spent(logged_in, db, user):  # noqa: F811
    bank = account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=50_000,
                              opening_date=dt.date(2026, 1, 1))
    wallet = account_svc.create(db, user.id, "現金", AccountType.CASH, opening_balance=999,
                                opening_date=dt.date(2026, 11, 1), track_balance=False)
    food = category_svc.get_or_create_path(db, user.id, "expense", "飲食")
    tx_svc.create(db, user.id, date=dt.date(2026, 11, 2), type_=TxType.TRANSFER, amount=3_000,
                  account_id=bank.id, to_account_id=wallet.id)
    tx_svc.create(db, user.id, date=dt.date(2026, 11, 5), type_=TxType.EXPENSE, amount=2_600,
                  account_id=wallet.id, category_id=food.id)
    rep = reports.monthly(db, user.id, 2026, 11)
    lines = {l.category.name: l.amount for l in rep.expense_lines}
    assert lines == {"飲食": 2_600, reports.PETTY_LABEL: 400}
    assert rep.expense_total == 3_000  # 提款就當作花掉
    cf = reports.activities(db, user.id, *NOV, rep.net)
    assert cf.lines == [] and cf.cash_change == -3_000  # 不會多出差額
    bs = reports.balance_sheet(db, user.id, 2026, dt.date(2026, 11, 20))
    assert all(g.label != "現金" for g in bs.assets)
    page = logged_in.get("/accounts").text
    assert "不追蹤餘額" in page and "帳戶合計" in page

    # 下個月用掉剩下的現金、沒有再提款：這一行是負數，支出合計 = 0
    tx_svc.create(db, user.id, date=dt.date(2026, 12, 3), type_=TxType.EXPENSE, amount=400,
                  account_id=wallet.id, category_id=food.id)
    dec = reports.monthly(db, user.id, 2026, 12)
    assert dec.expense_total == 0


def test_untrack_option_only_for_cash_like(db, user):
    bank = account_svc.create(db, user.id, "台新", AccountType.BANK, track_balance=False)
    assert bank.track_balance
    pay = account_svc.create(db, user.id, "LINE Pay", AccountType.STORED_VALUE, track_balance=False)
    assert not pay.track_balance
