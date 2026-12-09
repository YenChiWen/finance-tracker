"""外國股票：台幣交割、外幣交割（連動外幣部位）、零碎股、匯率換算市值。"""
import datetime as dt
from decimal import Decimal

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import fx, stocks
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401

D1, D2, D3 = dt.date(2025, 3, 3), dt.date(2025, 3, 10), dt.date(2025, 4, 1)


@pytest.fixture
def tw_settled(db, user):
    """複委託台幣交割：從這個帳戶扣新台幣。"""
    return account_svc.create(db, user.id, "複委託台幣", AccountType.BANK, opening_balance=500_000, use_stock=True)


@pytest.fixture
def fx_settled(db, user):
    """外幣交割：從這個帳戶的美金部位扣。"""
    acc = account_svc.create(db, user.id, "複委託外幣", AccountType.BANK, opening_balance=100_000,
                             use_stock=True, use_fx=True)
    acc.stock_settle = "FX"
    db.commit()
    return acc


def trade(db, user, acc, kind, symbol="AAPL", shares="", price="", date=D1, fee="", tax="", amount="",
          currency="USD", rate="", twd_amount=""):
    return stocks.create(db, user.id, kind=kind, date=date, account_id=acc.id, symbol=symbol, name="",
                         shares=str(shares), price=str(price), fee=str(fee), tax=str(tax), amount=str(amount),
                         note="", currency=currency, rate=rate, twd_amount=twd_amount)


def buy_usd(db, user, acc, twd, usd, date=D1):
    return fx.create(db, user.id, kind="exchange", date=date, form="spot", from_currency="TWD",
                     from_amount=str(twd), to_currency="USD", to_amount=str(usd), rate="", account_id=acc.id, note="")


def usd(db, user):
    return fx.build_book(fx.list_trades(db, user.id)).get("USD", "spot")


def balance(db, user, acc):
    return account_svc.balances(db, user.id)[acc.id]


def test_twd_settled_uses_actual_debit(db, user, tw_settled):
    t = trade(db, user, tw_settled, "buy", shares="10", price="150", fee="1.5", twd_amount="48,500")
    assert t.currency == "USD" and t.fx_amount == 150_150 and t.amount == 48_500
    assert Decimal(t.fx_rate) == Decimal("32.3010")  # 48,500 / 1,501.50
    assert balance(db, user, tw_settled) == 500_000 - 48_500
    h = stocks.build_book(stocks.list_trades(db, user.id))[0].get(tw_settled.id, "AAPL")
    assert h.shares == 10 and h.cost == Decimal(48_500)


def test_rate_defaults_to_fx_page_rate(db, user, tw_settled):
    fx.set_rate(db, user.id, "USD", D1, "32")
    t = trade(db, user, tw_settled, "buy", shares="2", price="100")
    assert t.amount == 6_400 and t.fx_rate == "32"
    with pytest.raises(ServiceError, match="匯率"):
        trade(db, user, tw_settled, "buy", symbol="7203", shares="100", price="2500", currency="JPY")


def test_fx_settled_moves_usd_not_twd(db, user, fx_settled):
    buy_usd(db, user, fx_settled, 32_000, 1_000)
    before = balance(db, user, fx_settled)
    t = trade(db, user, fx_settled, "buy", shares="5", price="150", fee="1", rate="32", date=D2)
    assert t.fx_amount == 75_100 and t.amount == 24_032
    assert balance(db, user, fx_settled) == before  # 沒有新台幣進出
    assert usd(db, user).qty == Decimal("249")
    # 賣出：美金回到外幣部位
    trade(db, user, fx_settled, "sell", shares="5", price="160", fee="1", rate="33", date=D3)
    assert usd(db, user).qty == Decimal("249") + Decimal("799")
    assert balance(db, user, fx_settled) == before
    # 外匯頁的換匯清單不列出股票的外幣進出
    assert fx.trades_in_month(db, user.id, 2025, 3) and all(t.id > 0 for t in fx.trades_in_month(db, user.id, 2025, 3))


def test_fx_settled_needs_enough_usd(db, user, fx_settled):
    first = buy_usd(db, user, fx_settled, 3_200, 100)
    with pytest.raises(ServiceError):
        trade(db, user, fx_settled, "buy", shares="1", price="150", rate="32", date=D2)
    trade(db, user, fx_settled, "buy", shares="0.5", price="150", rate="32", date=D2)
    # 刪掉換匯之後美金不夠買股票：擋下
    with pytest.raises(ServiceError):
        fx.delete(db, user.id, first.id)


def test_fractional_shares(db, user, tw_settled):
    trade(db, user, tw_settled, "buy", shares="0.5", price="100", rate="30")
    t = trade(db, user, tw_settled, "sell", shares="0.2", price="110", rate="30", date=D2)
    assert t.shares == 0 and t.units == "0.2"
    h = stocks.build_book(stocks.list_trades(db, user.id))[0].get(tw_settled.id, "AAPL")
    assert h.shares == Decimal("0.3") and stocks.fmt_shares(h.shares) == "0.3"
    with pytest.raises(ServiceError, match="只有"):
        trade(db, user, tw_settled, "sell", shares="1", price="110", rate="30", date=D3)


def test_japan_symbol_and_whole_shares(db, user, tw_settled):
    t = trade(db, user, tw_settled, "buy", symbol="7203", shares="100", price="2500", currency="JPY", rate="0.21")
    assert t.symbol == "7203.T" and t.amount == 52_500
    with pytest.raises(ServiceError, match="零碎股"):
        trade(db, user, tw_settled, "buy", symbol="7203", shares="0.5", price="2500", currency="JPY", rate="0.21")


def test_market_value_in_twd(db, user, tw_settled):
    trade(db, user, tw_settled, "buy", shares="10", price="150", rate="32")
    stocks.set_price(db, user.id, "AAPL", D2, "200")
    fx.set_rate(db, user.id, "USD", D2, "33")
    assert stocks.value_at(db, user.id, D2) == {"AAPL": 66_000}
    [pos] = stocks.overview(db, user.id).positions
    assert pos.currency == "USD" and pos.price == Decimal("200") and pos.value == Decimal("66000")
    assert stocks.value_by_account(db, user.id, D2) == {tw_settled.id: 66_000}


def test_dividend_with_withholding(db, user, fx_settled):
    buy_usd(db, user, fx_settled, 32_000, 1_000)
    trade(db, user, fx_settled, "buy", shares="5", price="150", rate="32", date=D2)
    t = trade(db, user, fx_settled, "cash_dividend", amount="3.5", tax="1.5", rate="32", date=D3)
    assert t.fx_amount == 350 and t.fx_tax == 150 and t.amount == 112
    assert usd(db, user).qty == Decimal("250") + Decimal("3.5")


def test_taiwan_stocks_unchanged(db, user, tw_settled):
    t = stocks.create(db, user.id, kind="buy", date=D1, account_id=tw_settled.id, symbol="2330", name="",
                      shares="1000", price="600", fee="", tax="", amount="", note="")
    assert t.currency == "TWD" and t.fx_amount is None and t.amount == 600_855


def test_switch_to_fx_settle_needs_enough_fx(db, user, tw_settled):
    trade(db, user, tw_settled, "buy", shares="10", price="150", rate="32")
    with pytest.raises(ServiceError, match="外幣不夠"):
        account_svc.update(db, user.id, tw_settled.id, stock_settle="FX")
    assert db.get(type(tw_settled), tw_settled.id).stock_settle == "TWD"


def test_foreign_form_round_trip(client, logged_in, db, user, tw_settled):  # noqa: F811
    r = logged_in.post("/stocks", headers={"HX-Request": "true"}, data={"kind": "buy", "date": "2025-03-03", "account_id": tw_settled.id,
                                         "symbol": "aapl", "shares": "0.5", "price": "150", "fee": "1",
                                         "currency": "USD", "rate": "32", "twd_amount": ""})
    assert r.status_code == 204
    [t] = stocks.list_trades(db, user.id)
    assert t.symbol == "AAPL" and t.units == "0.5" and t.amount == 2_432
    page = logged_in.get(f"/stocks/{t.id}/edit").text
    assert 'value="USD" checked' in page and 'value="0.5"' in page


def test_unrealized_split_into_price_and_fx(db, user, tw_settled):
    # 買 10 股 @ 100 美元、匯率 30 → 成本 30,000；之後股價 120、匯率 32 → 市值 38,400
    trade(db, user, tw_settled, "buy", shares="10", price="100", rate="30")
    stocks.set_price(db, user.id, "AAPL", D2, "120")
    fx.set_rate(db, user.id, "USD", D2, "32")
    [pos] = stocks.overview(db, user.id, D2).positions
    assert pos.unrealized == Decimal("8400")
    assert pos.price_gain == Decimal("6000")  # (1,200 − 1,000) 美元 × 30
    assert pos.fx_gain == Decimal("2400")  # 1,200 美元 × (32 − 30)
    # 賣掉一半：原幣成本照比例移出
    trade(db, user, tw_settled, "sell", shares="5", price="120", rate="32", date=D3)
    h = stocks.build_book(stocks.list_trades(db, user.id))[0].get(tw_settled.id, "AAPL")
    assert h.fx_cost == Decimal("500") and h.cost == Decimal("15000")


def test_market_update_fetches_foreign_prices_and_rates(db, user, tw_settled, monkeypatch):
    from app.services import market

    trade(db, user, tw_settled, "buy", shares="2", price="100", rate="30")
    asked = []
    monkeypatch.setattr(market, "fetch_foreign_price", lambda s: asked.append(s) or (Decimal("110"), D2))
    monkeypatch.setattr(market, "fetch_stock_prices", lambda: (_ for _ in ()).throw(AssertionError("沒有台股")))
    monkeypatch.setattr(market, "fetch_fx_rates", lambda: ({"USD": Decimal("31.5")}, D2))
    res = market.update_user(db, user.id)
    assert asked == ["AAPL"] and not res.errors
    assert stocks.latest_price(db, user.id, "AAPL") == (Decimal("110"), D2)
    assert fx.latest_rate(db, user.id, "USD")[0] == Decimal("31.5")  # 台幣交割也要有匯率才能算市值


def test_month_end_backfill_uses_foreign_source(db, user, tw_settled, monkeypatch):
    from app.services import market

    trade(db, user, tw_settled, "buy", shares="1", price="100", rate="30", date=dt.date(2025, 1, 10))
    monkeypatch.setattr(market, "MONTH_FETCH_DELAY", 0)
    monkeypatch.setattr(market, "month_market_close", lambda y, m: (_ for _ in ()).throw(AssertionError("台股來源")))
    monkeypatch.setattr(market, "fetch_foreign_month_close", lambda s, y, m: (Decimal("100") + m, market._month_end(y, m)))
    n = market.backfill_month_ends(db, user.id, today=dt.date(2025, 3, 15))
    assert n == 2 and stocks.latest_price(db, user.id, "AAPL", dt.date(2025, 2, 28))[0] == Decimal("102")
