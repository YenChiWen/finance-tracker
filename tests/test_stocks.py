import datetime as dt
from decimal import Decimal

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import reports as report_svc
from app.services import stocks
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

D1, D2, D3 = dt.date(2024, 1, 10), dt.date(2024, 1, 20), dt.date(2024, 2, 5)


@pytest.fixture
def broker(db, user):
    return account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=500_000,
                              use_stock=True, stock_fee_discount="0.6")


def trade(db, user, acc, kind, symbol="2330", shares="", price="", date=D1, fee="", tax="", amount=""):
    return stocks.create(db, user.id, kind=kind, date=date, account_id=acc.id, symbol=symbol, name="",
                         shares=str(shares), price=str(price), fee=str(fee), tax=str(tax), amount=str(amount), note="")


def holding(db, user, acc, symbol="2330"):
    book, _ = stocks.build_book(stocks.list_trades(db, user.id))
    return book.get(acc.id, symbol)


def test_fee_and_tax_rules(db, user, broker):
    assert stocks.calc_fee(Decimal(101000), broker) == 86  # 101000 × 0.1425% × 0.6，無條件捨去
    assert stocks.calc_fee(Decimal(5000), broker) == 20  # 最低手續費
    assert stocks.calc_tax(Decimal(78720), "0050") == 78  # ETF 0.1%
    assert stocks.calc_tax(Decimal(100000), "2330") == 300  # 股票 0.3%


def test_buy_reduces_settlement_account_but_is_not_spending(db, user, broker):
    t = trade(db, user, broker, "buy", shares=100, price="1010")
    assert (t.fee, t.tax, t.amount) == (86, 0, 101_086)
    assert account_svc.balances(db, user.id)[broker.id] == 500_000 - 101_086
    h = holding(db, user, broker)
    assert h.shares == 100 and h.cost == Decimal(101_086)
    assert tx_svc.list_between(db, user.id, dt.date(2024, 1, 1), dt.date(2024, 1, 31)) == []
    assert report_svc.monthly(db, user.id, 2024, 1).expense_total == 0


def test_sell_realized_gain(db, user, broker):
    trade(db, user, broker, "buy", "0050", 1000, "185.3")
    t = trade(db, user, broker, "sell", "0050", 400, "196.8", date=D3)
    assert (t.fee, t.tax, t.amount) == (67, 78, 78_575)
    h = holding(db, user, broker, "0050")
    assert h.shares == 600
    assert h.realized == Decimal(78_575) - Decimal(185_458) * 400 / 1000


def test_manual_fee_overrides(db, user, broker):
    t = trade(db, user, broker, "buy", shares=1000, price="50", fee="30")
    assert t.fee == 30 and t.amount == 50_030


def test_dividends(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")
    trade(db, user, broker, "cash_dividend", amount="3500", date=D2)
    trade(db, user, broker, "stock_dividend", shares=100, date=D2)
    h = holding(db, user, broker)
    assert h.shares == 1100 and h.dividends == 3500
    assert h.avg_cost < Decimal(100)
    assert account_svc.balances(db, user.id)[broker.id] == 500_000 - 100_085 + 3_500  # 手續費 100000 × 0.1425% × 0.6 = 85


def test_cannot_sell_more_than_held(db, user, broker):
    trade(db, user, broker, "buy", shares=100, price="100")
    with pytest.raises(ServiceError, match="只有"):
        trade(db, user, broker, "sell", shares=200, price="100", date=D2)


def test_cannot_delete_needed_buy(db, user, broker):
    first = trade(db, user, broker, "buy", shares=100, price="100")
    trade(db, user, broker, "sell", shares=50, price="110", date=D2)
    with pytest.raises(ServiceError, match="不夠"):
        stocks.delete(db, user.id, first.id)


def test_settlement_account_needs_switch(db, user, bank):
    with pytest.raises(ServiceError, match="股票"):
        trade(db, user, bank, "buy", shares=1, price="10")
    assert bank not in stocks.settlement_accounts(db, user.id)


def test_break_even_and_overview(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")
    stocks.set_price(db, user.id, "2330", D3, "110")
    [p] = stocks.overview(db, user.id).positions
    assert p.value == Decimal(110_000) and p.unrealized == Decimal(110_000 - 100_085)
    assert Decimal("100.3") < p.break_even < Decimal("100.5")  # 含買賣手續費與交易稅


def test_balance_sheet_has_stock_group(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")
    stocks.set_price(db, user.id, "2330", D3, "120")
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 2, 29))
    group = next(g for g in bs.assets if g.label == "股票")
    assert group.subtotal == [100_000, 120_000] and group.started == [True, True]
    assert [(l.label, l.values) for l in group.accounts] == [(broker.name, [100_000, 120_000])]


def test_year_stats(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")
    trade(db, user, broker, "sell", shares=500, price="120", date=D3)
    trade(db, user, broker, "cash_dividend", amount="800", date=D3)
    stats = stocks.year_stats(db, user.id, 2024, today=dt.date(2024, 3, 1))
    jan, feb = stats[0], stats[1]
    assert jan.bought == 100_085 and jan.count == 1
    assert feb.sold > 0 and feb.dividends == 800 and feb.realized > 0
    assert stats[5].end_value is None


def test_discount_input_formats(logged_in, db, user):
    for raw, expected in (("0.6", "0.6"), ("6", "0.6"), ("60", "0.6"), ("2.8折", "0.28")):
        name = f"戶{raw}"
        logged_in.post("/accounts/new", data={"name": name, "type": "bank", "balance": "0",
                                              "use_stock": "1", "stock_fee_discount": raw})
        acc = account_svc.get_by_name(db, user.id, name)
        assert acc.use_stock and acc.stock_fee_discount == expected, raw


def test_stock_pages(logged_in, db, user, broker):
    assert logged_in.get("/stocks").status_code == 200
    assert "交割帳戶" in logged_in.get("/stocks/new", headers={"HX-Request": "true"}).text
    r = logged_in.post("/stocks", headers={"HX-Request": "true"}, data={
        "kind": "buy", "date": "2024-01-10", "account_id": str(broker.id), "symbol": "2330",
        "name": "台積電", "shares": "100", "price": "1010",
    })
    assert r.headers.get("HX-Redirect") == "/stocks"
    page = logged_in.get("/stocks?month=2024-01").text
    assert "台積電" in page and "101,086" in page
    r = logged_in.post("/stocks/price", headers={"HX-Request": "true"},
                       data={"symbol": "2330", "date": "2024-02-01", "price": "1100"})
    assert r.headers.get("HX-Redirect") == "/stocks"
    assert "110,000" in logged_in.get("/stocks").text
    assert "台積電" not in logged_in.get("/transactions?month=2024-01&view=list").text


def test_dividends_count_as_income_in_cash_flow(logged_in, db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")
    trade(db, user, broker, "cash_dividend", amount="3500", date=D3)
    feb = report_svc.monthly(db, user.id, 2024, 2)
    assert feb.income_total == 3500
    assert [(l.category.name, l.amount) for l in feb.income_lines] == [("股票股利", 3500)]
    year = report_svc.yearly(db, user.id, 2024)
    row = next(r for r in year.income_rows if r.label == "股票股利")
    assert row.months[1] == 3500 and year.income_total.total == 3500 and year.net.total == 3500
    assert report_svc.monthly(db, user.id, 2024, 1).income_total == 0  # 買進不是支出、也不是收入
    page = logged_in.get("/reports/monthly?month=2024-02").text
    assert "股票股利" in page and 'href="/stocks?month=2024-02#month"' in page


def test_symbol_page_and_search(logged_in, db, user, broker):
    stocks.create(db, user.id, kind="buy", date=D1, account_id=broker.id, symbol="2330", name="台積電",
                  shares="100", price="1000", fee="", tax="", amount="", note="")
    trade(db, user, broker, "sell", "2330", 100, "1100", date=D2)  # 全部賣光
    trade(db, user, broker, "buy", "0050", 10, "180", date=D3)

    s = stocks.symbol_summary(db, user.id, "2330")
    assert s.shares == 0 and len(s.trades) == 2 and s.realized > 0 and s.sold_shares == 100

    page = logged_in.get("/stocks/symbol/2330").text
    assert "全部交易明細" in page and "賣出" in page and "台積電" in page
    assert 'href="/stocks/symbol/0050"' in logged_in.get("/stocks").text  # 持股可以點進個股

    # 已經出清的股票也查得到；代號或名稱都可以
    for q in ("2330", "台積"):
        r = logged_in.get(f"/stocks/search?q={q}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/stocks/symbol/2330", q
    listing = logged_in.get("/stocks/search").text
    assert "已出清" in listing and "持有 10 股" in listing
    assert "找不到" in logged_in.get("/stocks/search?q=9999").text
    assert logged_in.get("/stocks/symbol/9999").status_code == 404


def test_return_percentages(logged_in, db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="100")  # 成本 100,085
    stocks.set_price(db, user.id, "2330", D3, "110")
    s = stocks.symbol_summary(db, user.id, "2330")
    assert round(s.unrealized_pct, 2) == round(Decimal(9915) / Decimal(100085) * 100, 2)
    assert round(s.total_return_pct, 2) == round(Decimal(9915) / Decimal(100085) * 100, 2)
    page = logged_in.get("/stocks/symbol/2330").text
    assert "（+9.9%）" in page
    assert "（+9.9%）" in logged_in.get("/stocks").text


def test_managed_account_is_kept_out_of_my_numbers(db, user, broker, client, logged_in):  # noqa: F811
    """代管帳戶（幫別人操作）：照樣記錄買賣，但不算進資產、股票市值、報表與現金流。"""
    other = account_svc.create(db, user.id, "代操", AccountType.BANK, use_stock=True, managed=True)
    trade(db, user, broker, "buy", symbol="2330", shares=100, price="1000", date=D1)
    trade(db, user, other, "buy", symbol="2317", shares=1000, price="100", date=D1)
    trade(db, user, other, "sell", symbol="2317", shares=1000, price="110", date=D2)
    trade(db, user, other, "cash_dividend", symbol="2317", amount="500", date=D2)

    assert [p.holding.symbol for p in stocks.overview(db, user.id).positions] == ["2330"]
    assert stocks.overview(db, user.id, managed=True).realized > 0
    assert set(stocks.value_at(db, user.id, D3)) == {"2330"}

    bs = report_svc.balance_sheet(db, user.id, 2024, today=D3)
    labels = [l.label for g in bs.assets for l in g.accounts]
    assert "代操" not in labels and not any("2317" in x for x in labels)
    rep = report_svc.monthly(db, user.id, 2024, 1)
    assert rep.income_total == 0  # 代管帳戶的股利不是你的收入
    assert all(acc.name != "代操" for acc, _, _ in rep.balances)

    page = client.get("/stocks?view=managed").text
    assert "2317" in page and "代管" in page
    assert "2317" not in client.get("/stocks").text.split("目前持股")[1].split("每月")[0]
    assert "代管，不計入" in client.get("/accounts").text


# ---------------------------------------------------------------- 當沖


def test_day_trade_tax_halved_and_matched_to_same_day_buy(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")  # 原本庫存，成本 50
    buy = trade(db, user, broker, "buy", shares=1000, price="60", date=D2, fee="0")
    sell = trade(db, user, broker, "sell", shares=1000, price="61", date=D2, fee="0")
    assert sell.tax == 91  # 61,000 × 0.15%
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert book.day_trades == {sell.id: 1000}
    assert realized[sell.id] == Decimal(61_000 - 91 - buy.amount)  # 跟當天買進配對
    h = book.get(broker.id, "2330")
    assert h.shares == 1000 and h.cost == Decimal(50_000)  # 原本庫存的成本不變


def test_partial_day_trade(db, user, broker):
    trade(db, user, broker, "buy", shares=2000, price="50", date=D1, fee="0")
    trade(db, user, broker, "buy", shares=1000, price="60", date=D2, fee="0")
    sell = trade(db, user, broker, "sell", shares=3000, price="61", date=D2, fee="0")
    assert sell.tax == 91 + 366  # 1000 股當沖 0.15% + 2000 股一般 0.3%
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert book.day_trades[sell.id] == 1000
    assert realized[sell.id] == Decimal(sell.amount - 60_000 - 100_000)
    assert book.get(broker.id, "2330").shares == 0


def test_sell_first_day_trade(db, user, broker):
    """先賣後買：同一天的賣出排在買進之後處理，一樣算當沖。"""
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")
    sell = trade(db, user, broker, "sell", shares=1000, price="61", date=D2, fee="0", tax="91")
    buy = trade(db, user, broker, "buy", shares=1000, price="60", date=D2, fee="0")
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert book.day_trades == {sell.id: 1000}
    assert realized[sell.id] == Decimal(sell.amount - buy.amount)
    assert book.get(broker.id, "2330").cost == Decimal(50_000)


def test_etf_and_other_days_not_halved(db, user, broker):
    trade(db, user, broker, "buy", "0050", 1000, "100", date=D2, fee="0")
    etf = trade(db, user, broker, "sell", "0050", 1000, "100", date=D2, fee="0")
    assert etf.tax == 100  # ETF 還是 0.1%
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")
    other_day = trade(db, user, broker, "sell", shares=1000, price="50", date=D2, fee="0")
    assert other_day.tax == 150  # 不同天，0.3%
    assert stocks.calc_sell_tax(Decimal(50), 1000, 1000, "2330", dt.date(2028, 1, 3)) == 150  # 降稅期滿


def test_edit_sell_keeps_day_trade_tax(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="60", date=D2, fee="0")
    sell = trade(db, user, broker, "sell", shares=1000, price="61", date=D2, fee="0")
    stocks.update(db, user.id, sell.id, kind="sell", date=D2, account_id=broker.id, symbol="2330", name="",
                  shares="1000", price="62", fee="0", tax="", amount="", note="")
    assert sell.tax == 93  # 62,000 × 0.15%，不會把自己算成「已經賣掉」


def test_recent_symbols_only_last_two_months(db, user, broker):
    today = dt.date.today()
    trade(db, user, broker, "buy", "2330", 1000, "10", date=today - dt.timedelta(days=100))
    trade(db, user, broker, "buy", "2317", 1000, "10", date=today - dt.timedelta(days=30))
    trade(db, user, broker, "buy", "0050", 1000, "10", date=today - dt.timedelta(days=3))
    assert stocks.recent_symbols(db, user.id) == ["0050", "2317"]


def test_save_returns_to_current_stock_page(logged_in, db, user, broker):  # noqa: F811
    data = {"kind": "buy", "date": "2024-01-10", "account_id": str(broker.id), "symbol": "2330",
            "shares": "1000", "price": "10"}
    here = f"http://testserver/stocks?account={broker.id}&month=2024-01"
    r = logged_in.post("/stocks", data=data, headers={"HX-Request": "true", "HX-Current-URL": here})
    assert r.headers.get("HX-Refresh") == "true"  # 同一頁 → 重新整理，不跳到「全部」
    r = logged_in.post("/stocks", data=data, headers={"HX-Request": "true",
                                                       "HX-Current-URL": "http://testserver/stocks/new"})
    assert r.headers["HX-Redirect"] == "/stocks"


# ---------------------------------------------------------------- 先進先出


def test_fifo_sells_oldest_lot_first(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")
    trade(db, user, broker, "buy", shares=1000, price="70", date=D2, fee="0")
    sell = trade(db, user, broker, "sell", shares=1000, price="60", date=D3, fee="0", tax="0")
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert realized[sell.id] == Decimal(60_000 - 50_000)  # 扣最早那批（50 元）
    h = book.get(broker.id, "2330")
    assert h.shares == 1000 and h.cost == Decimal(70_000) and h.avg_cost == Decimal(70)


def test_fifo_partial_lot_and_across_lots(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")
    trade(db, user, broker, "buy", shares=1000, price="70", date=D2, fee="0")
    s1 = trade(db, user, broker, "sell", shares=500, price="60", date=D3, fee="0", tax="0")
    s2 = trade(db, user, broker, "sell", shares=1000, price="60", date=D3 + dt.timedelta(days=1), fee="0", tax="0")
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert realized[s1.id] == Decimal(30_000 - 25_000)
    assert realized[s2.id] == Decimal(60_000 - 25_000 - 35_000)  # 第一批剩 500 股 + 第二批 500 股
    assert book.get(broker.id, "2330").cost == Decimal(35_000)


def test_fifo_stock_dividend_spread_over_lots(db, user, broker):
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1, fee="0")
    trade(db, user, broker, "buy", shares=1000, price="70", date=D2, fee="0")
    trade(db, user, broker, "stock_dividend", shares=100, date=D2 + dt.timedelta(days=1))
    sell = trade(db, user, broker, "sell", shares=1050, price="60", date=D3, fee="0", tax="0")
    book, realized = stocks.build_book(stocks.list_trades(db, user.id))
    assert realized[sell.id] == Decimal(63_000 - 50_000)  # 第一批配到 50 股，共 1050 股、成本 50,000
    h = book.get(broker.id, "2330")
    assert h.shares == 1050 and h.cost == Decimal(70_000)


def test_cache_sees_pending_changes(db, user, broker):
    """先讀過（有快取），再新增一筆但還沒 flush，接著讀：結果要和沒有快取時一樣。

    SQLAdmin 會把 sessionmaker 設成 autoflush=False，這裡打開它，模擬查詢會自動寫入的情況。"""
    from app.models import StockTrade

    db.autoflush = True
    trade(db, user, broker, "buy", shares=1000, price="50", date=D1)
    assert len(stocks.list_trades(db, user.id)) == 1
    db.add(StockTrade(user_id=user.id, date=D2, kind="buy", account_id=broker.id, symbol="2330",
                      shares=1000, price="60", fee=0, tax=0, amount=60_000))
    assert len(stocks.list_trades(db, user.id)) == 2
    assert stocks.latest_price(db, user.id, "2330")[0] == Decimal(60)


def test_blocked_delete_shows_popup(logged_in, db, user, broker):
    first = trade(db, user, broker, "buy", shares=100, price="100")
    trade(db, user, broker, "sell", shares=50, price="110", date=D2)
    r = logged_in.post(f"/stocks/{first.id}/delete", headers={"HX-Request": "true"})
    assert "<script>alert(" in r.text and "後面的賣出會不夠" in r.text
    assert len(stocks.list_trades(db, user.id)) == 2


def test_day_trade_matches_whole_lots_first(db, user, bank):
    """同一天先買零股 300、再買整張 1,000，賣出 1,000：當沖配整張，留下零股那批。"""
    import datetime as _dt
    from app.services import stocks as _s
    acc = bank
    acc.use_stock = True
    db.commit()
    d = _dt.date(2024, 5, 2)
    for n, p in ((300, 134), (1000, 123)):
        _s.create(db, user.id, kind="buy", date=d, account_id=acc.id, symbol="6257", name="矽格",
                  shares=str(n), price=str(p), fee="0", tax="", amount=str(n * p), note="")
    _s.create(db, user.id, kind="sell", date=d, account_id=acc.id, symbol="6257", name="矽格",
              shares="1000", price="127.5", fee="0", tax="0", amount="127500", note="")
    h = _s.build_book(_s.list_trades(db, user.id))[0].get(acc.id, "6257")
    assert h.shares == 300 and h.cost == 300 * 134


def test_dividend_to_other_account_moves_cash_and_principal(db, user, broker, bank):
    from app.services import stock_deposits
    from app.services import statement

    trade(db, user, broker, "buy", shares="1000", price="100")
    before = account_svc.balances(db, user.id)
    div = stocks.create(db, user.id, kind="cash_dividend", date=D1, account_id=broker.id, symbol="2330",
                        name="台積電", shares="", price="", fee="", tax="", amount="5000", note="",
                        cash_account_id=bank.id)
    after = account_svc.balances(db, user.id)
    assert after[broker.id] == before[broker.id]
    assert after[bank.id] == before[bank.id] + 5000
    assert stock_deposits.totals_by_account(db, user.id) == {broker.id: -5000, bank.id: 5000}
    entries = statement.statement(db, user.id, bank.id, D1.replace(day=1), D1).entries
    assert any(e.amount == 5000 and "股利" in e.title for e in entries)

    # 改回存進交割戶：自動產生的本金紀錄要消失
    stocks.update(db, user.id, div.id, kind="cash_dividend", date=D1, account_id=broker.id, symbol="2330",
                  name="台積電", shares="", price="", fee="", tax="", amount="5000", note="", cash_account_id="")
    assert account_svc.balances(db, user.id)[broker.id] == before[broker.id] + 5000
    assert not any(stock_deposits.totals_by_account(db, user.id).values())

    stocks.update(db, user.id, div.id, kind="cash_dividend", date=D1, account_id=broker.id, symbol="2330",
                  name="台積電", shares="", price="", fee="", tax="", amount="5000", note="", cash_account_id=bank.id)
    stocks.delete(db, user.id, div.id)
    assert stock_deposits.list_all(db, user.id, managed=None) == []


def test_multi_account_dividend_with_expected_amount(db, user, broker, bank):
    from app.services import stock_deposits

    other = account_svc.create(db, user.id, "交割戶2", AccountType.BANK, opening_balance=500_000, use_stock=True)
    trade(db, user, broker, "buy", shares="2000", price="100", date=D1)
    trade(db, user, other, "buy", shares="1000", price="100", date=D1)
    trade(db, user, other, "buy", shares="500", price="100", date=D3)  # 除息日當天才買：不算
    common = dict(kind="cash_dividend", date=D3, symbol="2330", name="", shares="", price="", fee="", tax="",
                  note="", cash_account_id=bank.id, ex_date=D3, per_share="4.5")
    made = stocks.create_dividends(db, user.id, items=[(broker.id, "8990"), (other.id, "4500"), (bank.id, "")],
                                   **common)
    assert [(t.account_id, t.amount, t.div_expected) for t in made] == [(broker.id, 8990, 8990), (other.id, 4500, 4500)]
    assert made[0].div_per_share == "4.5" and made[0].ex_date == D3
    assert (made[0].div_fee, made[1].div_fee) == (10, 0)
    assert stock_deposits.totals_by_account(db, user.id) == {broker.id: -8990, other.id: -4500, bank.id: 13490}

    with pytest.raises(ServiceError):
        stocks.create_dividends(db, user.id, items=[(broker.id, "")], **common)
    with pytest.raises(ServiceError):
        stocks.create_dividends(db, user.id, items=[(broker.id, "1")], **{**common, "per_share": ""})


def test_multi_dividend_form_and_shares_endpoint(logged_in, db, user):  # noqa: F811
    from app.models import StockTrade

    acc = account_svc.create(db, user.id, "證券戶", AccountType.BANK, opening_balance=100_000, use_stock=True)
    trade(db, user, acc, "buy", shares="1000", price="10", date=D1)
    r = logged_in.get(f"/stocks/dividend-shares?symbol=2330&ex_date={D3.isoformat()}")
    assert r.json() == {str(acc.id): "1000"}
    r = logged_in.post("/stocks", data={"kind": "cash_dividend", "date": D3.isoformat(), "symbol": "2330",
                                        "multi_account": [str(acc.id)], "multi_amount": ["2500"],
                                        "ex_date": D3.isoformat(), "per_share": "2.5"},
                       headers={"HX-Request": "true"})
    assert r.status_code in (200, 204)
    t = db.query(StockTrade).filter_by(kind="cash_dividend").one()
    assert (t.amount, t.div_expected, t.div_fee) == (2500, 2490, 10)


def test_merged_dividend_fee_goes_to_receiving_account(db, user, broker, bank):
    bank.use_stock = True
    trade(db, user, broker, "buy", shares="1000", price="10", date=D1)
    trade(db, user, bank, "buy", shares="1000", price="10", date=D1)
    made = stocks.create_dividends(db, user.id, items=[(broker.id, "2000"), (bank.id, "1990")],
                                   kind="cash_dividend", date=D3, symbol="2330", name="", shares="", price="",
                                   fee="", tax="", note="", cash_account_id=bank.id, ex_date=D3, per_share="2",
                                   div_fee="10")
    assert [(t.div_expected, t.div_fee) for t in made] == [(2000, 0), (1990, 10)]


def test_separate_dividends_each_pay_fee(db, user, broker, bank):
    bank.use_stock = True
    trade(db, user, broker, "buy", shares="1000", price="10", date=D1)
    trade(db, user, bank, "buy", shares="1000", price="10", date=D1)
    made = stocks.create_dividends(db, user.id, items=[(broker.id, "1990"), (bank.id, "1990")],
                                   kind="cash_dividend", date=D3, symbol="2330", name="", shares="", price="",
                                   fee="", tax="", note="", cash_account_id="", ex_date=D3, per_share="2",
                                   div_fee="10")
    assert [(t.div_expected, t.div_fee) for t in made] == [(1990, 10), (1990, 10)]
