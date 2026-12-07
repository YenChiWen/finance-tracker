import datetime as dt

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import stock_deposits as dep_svc
from app.services import stocks
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401


@pytest.fixture
def broker(db, user):
    return account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=100_000, use_stock=True)


def test_deposits_total_and_no_balance_effect(db, user, broker):
    assert dep_svc.total(db, user.id) is None
    dep_svc.create(db, user.id, account_id=broker.id, date=dt.date(2024, 1, 2), amount="200000+10000")
    dep_svc.create(db, user.id, account_id=broker.id, date=None, amount="-(50000)", note="舊資料")
    assert dep_svc.total(db, user.id) == 160_000
    assert dep_svc.total(db, user.id, managed=True) is None
    assert account_svc.balances(db, user.id)[broker.id] == 100_000
    rows = dep_svc.list_all(db, user.id)
    assert rows[-1].date is None  # 日期不詳排最後


def test_deposit_validation(db, user, broker):
    plain = account_svc.create(db, user.id, "一般", AccountType.BANK)
    with pytest.raises(ServiceError):
        dep_svc.create(db, user.id, account_id=plain.id, date=None, amount="100")
    with pytest.raises(ServiceError):
        dep_svc.create(db, user.id, account_id=broker.id, date=None, amount="0")


def test_trend_points(db, user, broker):
    from app.models import StockTrade

    db.add(StockTrade(user_id=user.id, date=dt.date(2025, 1, 5), kind="buy", account_id=broker.id, symbol="2330",
                      name="台積電", shares=100, price="1000", fee=20, tax=0, amount=100_020, note=""))
    db.commit()
    pts = stocks.trend(db, user.id, months=None, today=dt.date(2025, 3, 10))
    assert [p.date for p in pts] == [dt.date(2025, 1, 31), dt.date(2025, 2, 28), dt.date(2025, 3, 10)]
    assert pts[-1].cost == 100_020 and pts[-1].value == 100_000
    assert stocks.trend_chart(pts) is not None


def test_deposit_pages(logged_in, db, user, broker):  # noqa: F811
    r = logged_in.post("/stocks/deposits", headers={"HX-Request": "true"},
                       data={"account_id": str(broker.id), "amount": "1000000", "kind": "in", "date": "2024-05-01", "note": "開戶"})
    assert r.status_code in (200, 204, 303)
    [d] = dep_svc.list_all(db, user.id)
    assert d.amount == 1_000_000
    assert "1,000,000" in logged_in.get("/stocks/deposits").text
    assert "投入本金" in logged_in.get("/stocks").text
    assert logged_in.get(f"/stocks/deposits/{d.id}/edit").status_code == 200
    logged_in.post(f"/stocks/deposits/{d.id}", headers={"HX-Request": "true"},
                   data={"account_id": str(broker.id), "amount": "300000", "kind": "out", "date": "", "note": ""})
    db.expire_all()
    assert dep_svc.get(db, user.id, d.id).amount == -300_000
    logged_in.post(f"/stocks/deposits/{d.id}/delete", headers={"HX-Request": "true"})
    assert dep_svc.list_all(db, user.id) == []
