import datetime as dt
from decimal import Decimal

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import pledges
from app.services import reports as report_svc
from app.services import stocks
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

D1, D2, D3, D4 = dt.date(2024, 1, 5), dt.date(2024, 1, 10), dt.date(2024, 2, 10), dt.date(2024, 3, 10)


@pytest.fixture
def broker(db, user):
    acc = account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=500_000, use_stock=True)
    stocks.create(db, user.id, kind="buy", date=D1, account_id=acc.id, symbol="2330", name="台積電",
                  shares="1000", price="100", fee="", tax="", amount="", note="")
    stocks.set_price(db, user.id, "2330", D1, "100")
    return acc


def pledge(db, user, broker, shares="600", principal="40000", date=D2):
    return pledges.create(db, user.id, date=date, account_id=broker.id, symbol="2330", shares=shares,
                          principal=principal, loan_account_id=broker.id, rate="2.5")


def test_pledge_flows_and_ratio(db, user, broker):
    before = account_svc.balances(db, user.id)[broker.id]
    p = pledge(db, user, broker)
    assert account_svc.balances(db, user.id)[broker.id] == before + 40_000  # 借款撥入
    st = pledges.state_of(p, price=(Decimal(100), D1))
    assert st.shares == 600 and st.principal == 40_000
    assert st.ratio == Decimal(150) and st.level == "warn"  # 60,000 / 40,000

    pledges.add_event(db, user.id, p.id, kind="interest", date=D3, amount="83", account_id=broker.id)
    pledges.add_event(db, user.id, p.id, kind="repay", date=D3, amount="10000", account_id=broker.id)
    assert account_svc.balances(db, user.id)[broker.id] == before + 40_000 - 83 - 10_000
    assert pledges.state_of(p).principal == 30_000


def test_pledged_shares_cannot_be_sold(db, user, broker):
    pledge(db, user, broker, shares="600")
    with pytest.raises(ServiceError, match="質押中"):
        stocks.create(db, user.id, kind="sell", date=D3, account_id=broker.id, symbol="2330", name="",
                      shares="500", price="110", fee="", tax="", amount="", note="")
    # 400 股沒質押，可以賣
    stocks.create(db, user.id, kind="sell", date=D3, account_id=broker.id, symbol="2330", name="",
                  shares="400", price="110", fee="", tax="", amount="", note="")


def test_release_then_sell(db, user, broker):
    p = pledge(db, user, broker, shares="600")
    pledges.add_event(db, user.id, p.id, kind="release", date=D3, shares="600")
    stocks.create(db, user.id, kind="sell", date=D4, account_id=broker.id, symbol="2330", name="",
                  shares="1000", price="110", fee="", tax="", amount="", note="")


def test_cannot_pledge_more_than_held(db, user, broker):
    with pytest.raises(ServiceError, match="質押中"):
        pledge(db, user, broker, shares="1500")
    p = pledge(db, user, broker, shares="600")
    with pytest.raises(ServiceError, match="質押中"):
        pledges.add_event(db, user.id, p.id, kind="add", date=D3, shares="500")
    with pytest.raises(ServiceError, match="還款金額超過"):
        pledges.add_event(db, user.id, p.id, kind="repay", date=D3, amount="50000", account_id=broker.id)


def test_closed_when_repaid_and_released(db, user, broker):
    p = pledge(db, user, broker)
    pledges.add_event(db, user.id, p.id, kind="repay", date=D3, amount="40000", account_id=broker.id)
    pledges.add_event(db, user.id, p.id, kind="release", date=D3, shares="600")
    assert pledges.state_of(p).is_closed
    assert pledges.summary(db, user.id).states == []


def test_reports(db, user, broker):
    p = pledge(db, user, broker)
    pledges.add_event(db, user.id, p.id, kind="interest", date=D3, amount="83", account_id=broker.id)
    feb = report_svc.monthly(db, user.id, 2024, 2)
    assert ("質押利息", 83) in [(l.category.name, l.amount) for l in feb.expense_lines]
    assert feb.expense_total == 83
    year = report_svc.yearly(db, user.id, 2024)
    assert next(r for r in year.expense_rows if r.label == "質押利息").months[1] == 83
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 2, 29))
    group = next(g for g in bs.liabilities if g.label == "股票質押")
    assert group.subtotal == [40_000, 40_000]


def test_accrued_interest(db, user, broker):
    p = pledge(db, user, broker)  # 40,000 × 2.5%
    st = pledges.state_of(p, as_of=D2 + dt.timedelta(days=365))
    assert st.accrued_interest == 1000


def test_pledge_pages(logged_in, db, user, broker):
    assert "可質押 1,000 股" in logged_in.get("/stocks/pledges/new", headers={"HX-Request": "true"}).text
    r = logged_in.post("/stocks/pledges", headers={"HX-Request": "true"}, data={
        "holding": f"{broker.id}:2330", "shares": "600", "principal": "40000",
        "loan_account_id": str(broker.id), "rate": "2.5", "date": "2024-01-10",
    })
    assert r.headers.get("HX-Redirect") == "/stocks#pledges"
    page = logged_in.get("/stocks").text
    assert "質押 600 股" in page and "整戶維持率" in page and "40,000" in page
    [p] = pledges.list_pledges(db, user.id)
    sheet = logged_in.post(f"/stocks/pledges/{p.id}/events", headers={"HX-Request": "true"},
                           data={"kind": "repay", "date": "2024-02-10", "amount": "5000",
                                 "account_id": str(broker.id)}).text
    assert "35,000" in sheet
    assert "質押" in logged_in.get("/stocks/symbol/2330").text


def test_close_out_repays_and_releases_everything(db, user, broker):
    p = pledge(db, user, broker)
    pledges.add_event(db, user.id, p.id, kind="repay", date=D3, amount="10000", account_id=broker.id)
    before = account_svc.balances(db, user.id)[broker.id]
    pledges.close_out(db, user.id, p.id, date=D4, account_id=broker.id, interest="120")
    st = pledges.state_of(p)
    assert st.is_closed and st.interest_paid == 120
    assert account_svc.balances(db, user.id)[broker.id] == before - 30_000 - 120
    assert pledges.pledged_shares(db, user.id).get((broker.id, "2330"), 0) == 0
    with pytest.raises(ServiceError, match="已經結清"):
        pledges.close_out(db, user.id, p.id, date=D4, account_id=broker.id)


def test_close_out_rejects_date_before_start(db, user, broker):
    p = pledge(db, user, broker)
    with pytest.raises(ServiceError):
        pledges.close_out(db, user.id, p.id, date=D1, account_id=broker.id)
    assert not pledges.state_of(p).is_closed


def test_close_out_web(logged_in, db, user, broker):  # noqa: F811
    p = pledge(db, user, broker)
    r = logged_in.post(f"/stocks/pledges/{p.id}/close", data={"date": D4.isoformat(), "account_id": broker.id},
                       headers={"HX-Request": "true"})
    assert r.status_code == 200 and "已結清" in r.text and r.headers.get("HX-Trigger") == "dataChanged"


def test_account_level_maintenance_ratio(db, user, broker):
    """券商看整戶：同一個證券戶的質押合計算維持率；不同證券戶各算各的。"""
    other = account_svc.create(db, user.id, "第二證券戶", AccountType.BANK, opening_balance=0, use_stock=True)
    stocks.create(db, user.id, kind="buy", date=D1, account_id=other.id, symbol="2330", name="台積電",
                  shares="100", price="100", fee="", tax="", amount="", note="")
    pledge(db, user, broker, shares="200", principal="15000")  # 單筆 20,000 / 15,000 = 133%
    pledge(db, user, broker, shares="400", principal="5000")  # 單筆 40,000 / 5,000 = 800%
    pledges.create(db, user.id, date=D2, account_id=other.id, symbol="2330", shares="100",
                   principal="9000", loan_account_id=other.id, rate="")
    groups = {g.account.id: g for g in pledges.by_account(pledges.states(db, user.id))}
    mine = groups[broker.id]
    assert (mine.principal, mine.collateral_value) == (20_000, 60_000)
    assert mine.ratio == Decimal(300) and mine.level == "ok"  # 整戶 60,000 / 20,000，沒有因為單筆 133% 而警告
    assert groups[other.id].ratio < Decimal(130) and groups[other.id].level == "danger"
    assert pledges.account_summary(db, user.id, broker.id).ratio == Decimal(300)


def test_stock_page_account_tabs(logged_in, db, user, broker):
    other = account_svc.create(db, user.id, "第二證券戶", AccountType.BANK, opening_balance=0, use_stock=True)
    stocks.create(db, user.id, kind="buy", date=D1, account_id=other.id, symbol="2317", name="鴻海",
                  shares="1000", price="100", fee="", tax="", amount="", note="")
    page = logged_in.get("/stocks").text
    assert f'href="/stocks?view=a{broker.id}"' in page and f'href="/stocks?view=a{other.id}"' in page
    only = logged_in.get(f"/stocks?view=a{other.id}").text
    assert "鴻海" in only and "台積電" not in only
    assert f"account_id={other.id}" in only  # 記一筆預設這個帳戶
    assert logged_in.get("/stocks?view=a99999").status_code == 200  # 找不到的帳戶就看全部


def _buy(db, user, broker, date, shares, price):
    stocks.create(db, user.id, kind="buy", date=date, account_id=broker.id, symbol="2330", name="台積電",
                  shares=str(shares), price=str(price), fee="0", tax="", amount=str(shares * price), note="")


def _sell(db, user, broker, date, shares, price):
    return stocks.create(db, user.id, kind="sell", date=date, account_id=broker.id, symbol="2330", name="台積電",
                         shares=str(shares), price=str(price), fee="0", tax="0", amount=str(shares * price), note="")


def _gain(db, user, trade):
    _, realized = stocks.build_book(stocks.list_trades(db, user.id))
    return realized[trade.id]


def test_sell_skips_pledged_lots(db, user, broker):
    """質押凍結最早的 1,000 股（成本 100），後來買的 500 股（成本 200）才是能賣的。"""
    pledge(db, user, broker, shares="1000")
    _buy(db, user, broker, D3, 500, 200)
    t = _sell(db, user, broker, D4, 500, 210)
    assert _gain(db, user, t) == 500 * 10
    h = stocks.build_book(stocks.list_trades(db, user.id))[0].get(broker.id, "2330")
    assert h.shares == 1000 and h.lots[0].date == D1  # 剩下的是質押中那批


def test_released_lots_sold_first_again(db, user, broker):
    p = pledge(db, user, broker, shares="1000")
    _buy(db, user, broker, D3, 500, 200)
    pledges.add_event(db, user.id, p.id, kind="release", date=D4, shares="1000")
    t = _sell(db, user, broker, D4, 500, 210)  # 同一天先解除再賣：照先進先出賣最早那批
    assert _gain(db, user, t) == 500 * 110 - 71  # 第一批成本含手續費 142
