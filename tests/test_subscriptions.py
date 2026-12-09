import datetime as dt

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import stocks
from app.services import subscriptions as sub_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401

D1, D2 = dt.date(2024, 3, 4), dt.date(2024, 3, 6)


@pytest.fixture
def broker(db, user):
    return account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=100_000, use_stock=True)


def bal(db, user, acc, day=None):
    return account_svc.balances(db, user.id, day)[acc.id]


def test_lost_subscription_deducts_then_refunds(db, user, broker):
    s = sub_svc.create(db, user.id, date=D1, account_id=broker.id, symbol="6770", name="力積電", count="1",
                       shares="1000", price="40", deducted="", result="lost", refund_date=D2, refund="", note="")
    assert s.deducted == 40_070 and s.refund == 40_050 and s.fee == 20
    assert bal(db, user, broker, D1) == 100_000 - 40_070
    assert bal(db, user, broker, D2) == 100_000 - 20
    assert sub_svc.year_stats(db, user.id)[0].fees == 20


def test_won_subscription_becomes_buy(db, user, broker):
    s = sub_svc.create(db, user.id, date=D1, account_id=broker.id, symbol="3036", name="文曄", count="1",
                       shares="1000", price="95", deducted="", result="won", refund_date=None, refund="", note="")
    [t] = stocks.list_trades(db, user.id)
    assert t.id == s.trade_id and t.amount == 95_070 and t.fee == 70 and t.shares == 1000
    assert bal(db, user, broker) == 100_000 - 95_070  # 只扣一次
    sub_svc.update(db, user.id, s.id, date=D1, account_id=broker.id, symbol="3036", name="文曄", count="1",
                   shares="1000", price="95", deducted="", result="lost", refund_date=D2, refund="", note="")
    assert stocks.list_trades(db, user.id) == [] and bal(db, user, broker) == 100_000 - 20


def test_validation(db, user, broker):
    with pytest.raises(ServiceError, match="退款日期"):
        sub_svc.create(db, user.id, date=D1, account_id=broker.id, symbol="", name="", count="1", shares="",
                       price="", deducted="40070", result="lost", refund_date=None, refund="", note="")


def test_parse_legacy():
    got = sub_svc.parse_legacy("舊資料：股票申購 2 檔未中籤（扣 125,740，10/15 前退回 125,700）", dt.date(2026, 10, 13))
    assert got == {"count": 2, "deducted": 125_740, "refund_date": dt.date(2026, 10, 15), "refund": 125_700}
    got = sub_svc.parse_legacy("舊資料：股票申購未中籤（扣 10,070，01/03 退回 10,050）", dt.date(2023, 12, 29))
    assert got["refund_date"] == dt.date(2024, 1, 3)


def test_subscription_pages(logged_in, db, user, broker):  # noqa: F811
    r = logged_in.post("/stocks/subscriptions", headers={"HX-Request": "true"}, data={
        "date": "2024-03-04", "account_id": str(broker.id), "symbol": "6770", "name": "力積電", "count": "1",
        "shares": "1000", "price": "40", "deducted": "", "result": "lost", "refund_date": "2024-03-06", "refund": "", "note": ""})
    assert r.status_code == 204
    page = logged_in.get("/stocks/subscriptions?year=2024").text
    assert "力積電" in page and "未中籤" in page
    assert 'href="/stocks/subscriptions"' in logged_in.get("/stocks").text
    [s] = sub_svc.list_all(db, user.id)
    assert "申購扣款" in logged_in.get(f"/accounts/{broker.id}/statement?month=2024-03").text
    assert logged_in.get(f"/stocks/subscriptions/{s.id}/edit", headers={"HX-Request": "true"}).status_code == 200


def test_cannot_drop_won_buy_that_later_sale_needs(db, user, broker):
    """中籤的買進後來賣掉了：刪掉申購或改成沒中籤都要擋下。"""
    kw = dict(date=D1, account_id=broker.id, symbol="3036", name="文曄", count="1",
              shares="1000", price="95", deducted="", refund_date=None, refund="", note="")
    s = sub_svc.create(db, user.id, result="won", **kw)
    stocks.create(db, user.id, kind="sell", date=D2, account_id=broker.id, symbol="3036", name="",
                  shares="1000", price="100", fee="", tax="", amount="", note="")
    with pytest.raises(ServiceError, match="不夠"):
        sub_svc.delete(db, user.id, s.id)
    with pytest.raises(ServiceError, match="不夠"):
        sub_svc.update(db, user.id, s.id, result="lost", **{**kw, "refund_date": D2})
    assert len(stocks.list_trades(db, user.id)) == 2 and sub_svc.get(db, user.id, s.id).trade_id
