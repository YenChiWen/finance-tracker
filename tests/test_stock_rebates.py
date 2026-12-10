import datetime as dt

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import reports
from app.services import statement
from app.services import stock_rebates as rb_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401


@pytest.fixture
def broker(db, user):
    return account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=100_000, use_stock=True)


def test_rebate_adds_to_balance_and_total(db, user, other_user, broker):
    rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 3, 13), amount="120")
    rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 4, 12), amount="80")
    assert rb_svc.total(db, user.id) == 200
    assert rb_svc.total(db, other_user.id) == 0
    assert account_svc.balances(db, user.id)[broker.id] == 100_200
    assert account_svc.balances(db, user.id, dt.date(2024, 3, 31))[broker.id] == 100_120


def test_rebate_validation(db, user, other_user, broker):
    with pytest.raises(ServiceError):
        rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 1, 1), amount="0")
    with pytest.raises(ServiceError):
        rb_svc.create(db, user.id, account_id=broker.id, date=None, amount="10")
    r = rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 1, 1), amount="10")
    with pytest.raises(ServiceError):
        rb_svc.get(db, other_user.id, r.id)


def test_rebate_in_cashflow_and_statement(db, user, broker):
    rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 3, 13), amount="150")
    cf = reports.activities(db, user.id, dt.date(2024, 3, 1), dt.date(2024, 3, 31), 0)
    line = next(l for l in cf.lines if "折讓" in l.label)
    assert line.amount == 150 and cf.cash_change == 150
    st = statement.statement(db, user.id, broker.id, dt.date(2024, 3, 1), dt.date(2024, 3, 31))
    assert any(e.amount == 150 and "折讓" in e.title for e in st.entries)


def test_rebate_pages(logged_in, db, user, broker):  # noqa: F811
    h = {"HX-Request": "true"}
    r = logged_in.post("/stocks/rebates", headers=h,
                       data={"date": "2024-03-13", "account_id": str(broker.id), "amount": "321", "note": ""})
    assert r.status_code == 204
    assert "321" in logged_in.get("/stocks/rebates").text
    assert "手續費折讓" in logged_in.get("/stocks").text
    rid = rb_svc.list_all(db, user.id)[0].id
    assert logged_in.get(f"/stocks/rebates/{rid}/edit").status_code == 200
    r = logged_in.post(f"/stocks/rebates/{rid}", headers=h,
                       data={"date": "2024-03-14", "account_id": str(broker.id), "amount": "300", "note": "x"})
    assert r.status_code == 204
    assert logged_in.post(f"/stocks/rebates/{rid}/delete", headers=h).status_code == 204
    assert rb_svc.total(db, user.id) == 0


def test_rebate_sql_aggregates_boundary_and_managed(db, user, broker):
    assert rb_svc.total(db, user.id) == 0
    assert rb_svc.twd_flows(db, user.id) == {}

    managed = account_svc.create(db, user.id, "代管券商", AccountType.BANK, use_stock=True, managed=True)
    rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 3, 10), amount="100")
    rb_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 3, 20), amount="250")
    rb_svc.create(db, user.id, account_id=managed.id, date=dt.date(2024, 3, 15), amount="500")

    assert rb_svc.total(db, user.id, managed=False) == 350
    assert rb_svc.total(db, user.id, managed=True) == 500
    assert rb_svc.total(db, user.id, managed=None) == 850
    assert rb_svc.total(db, user.id, account_id=broker.id) == 350
    assert rb_svc.twd_flows(db, user.id, as_of=dt.date(2024, 3, 10)) == {broker.id: 100}
    assert rb_svc.twd_flows(db, user.id, as_of=dt.date(2024, 3, 15)) == {broker.id: 100, managed.id: 500}
    assert rb_svc.twd_flows(db, user.id) == {broker.id: 350, managed.id: 500}
