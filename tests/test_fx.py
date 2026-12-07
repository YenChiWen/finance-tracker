import datetime as dt
from decimal import Decimal

import pytest

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import fx
from app.services import reports as report_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

D1, D2, D3 = dt.date(2024, 1, 10), dt.date(2024, 1, 20), dt.date(2024, 2, 5)


@pytest.fixture(autouse=True)
def bank_for_fx(request):
    """這個檔案裡的銀行帳戶預設都勾了「用於外匯」。"""
    if "bank" in request.fixturenames:
        bank = request.getfixturevalue("bank")
        db = request.getfixturevalue("db")
        bank.use_fx = True
        db.commit()


def buy(db, user, bank, twd, usd, date=D1, currency="USD", form="spot", rate=""):
    return fx.create(db, user.id, kind="exchange", date=date, form=form, from_currency="TWD",
                     from_amount=str(twd), to_currency=currency, to_amount=str(usd), rate=rate,
                     account_id=bank.id, note="")


def sell(db, user, bank, usd, twd, date=D3, currency="USD"):
    return fx.create(db, user.id, kind="exchange", date=date, form="spot", from_currency=currency,
                     from_amount=str(usd), to_currency="TWD", to_amount=str(twd), rate="",
                     account_id=bank.id, note="")


def holding(db, user, currency="USD", form="spot"):
    return fx.build_book(fx.list_trades(db, user.id)).get(currency, form)


def test_buy_reduces_bank_but_is_not_spending(db, user, bank):
    t = buy(db, user, bank, 30_500, 1000)
    assert t.rate == "30.5"  # 沒填匯率時自動算
    assert account_svc.balances(db, user.id)[bank.id] == 10_000 - 30_500
    h = holding(db, user)
    assert h.qty == Decimal("1000") and h.cost == Decimal("30500") and h.avg_rate == Decimal("30.5")
    # 不是消費：不在明細、不算支出
    assert tx_svc.list_between(db, user.id, dt.date(2024, 1, 1), dt.date(2024, 1, 31)) == []
    assert report_svc.monthly(db, user.id, 2024, 1).expense_total == 0


def test_interest_lowers_average_cost(db, user, bank):
    buy(db, user, bank, 30_000, 1000)
    fx.create(db, user.id, kind="interest", date=D2, form="spot", from_currency="", from_amount="",
              to_currency="USD", to_amount="2.5", rate="", account_id=None, note="")
    h = holding(db, user)
    assert h.qty == Decimal("1002.5") and h.cost == Decimal("30000")
    assert h.avg_rate < Decimal("30")


def test_sell_records_realized_gain(db, user, bank):
    buy(db, user, bank, 30_000, 1000)
    sell(db, user, bank, 400, 12_800)  # 平均成本 30，賣在 32
    h = holding(db, user)
    assert h.qty == Decimal("600") and h.cost == Decimal("18000")
    assert h.realized == Decimal("800")
    assert account_svc.balances(db, user.id)[bank.id] == 10_000 - 30_000 + 12_800


def test_cannot_sell_more_than_held(db, user, bank):
    buy(db, user, bank, 3_000, 100)
    with pytest.raises(ServiceError, match="只有"):
        sell(db, user, bank, 150, 4_500)
    assert holding(db, user).qty == Decimal("100")  # 沒有寫入


def test_cannot_delete_buy_that_later_sale_needs(db, user, bank):
    first = buy(db, user, bank, 3_000, 100)
    sell(db, user, bank, 80, 2_500)
    with pytest.raises(ServiceError, match="不夠"):
        fx.delete(db, user.id, first.id)
    assert fx.get(db, user.id, first.id)


def test_foreign_to_foreign_moves_cost(db, user, bank):
    buy(db, user, bank, 30_000, 1000)
    fx.create(db, user.id, kind="exchange", date=D2, form="spot", from_currency="USD", from_amount="500",
              to_currency="JPY", to_amount="75000", rate="", account_id=bank.id, note="")
    usd, jpy = holding(db, user, "USD"), holding(db, user, "JPY")
    assert usd.qty == Decimal("500") and usd.cost == Decimal("15000")
    assert jpy.qty == Decimal("75000") and jpy.cost == Decimal("15000")
    # 沒有新台幣進出，所以不連結銀行帳戶
    assert account_svc.balances(db, user.id)[bank.id] == 10_000 - 30_000


def test_spot_and_cash_tracked_separately(db, user, bank):
    buy(db, user, bank, 3_000, 100, form="spot")
    buy(db, user, bank, 3_100, 100, form="cash")
    assert holding(db, user, form="spot").cost == Decimal("3000")
    assert holding(db, user, form="cash").cost == Decimal("3100")


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"account_id": None}, "帳戶"),
        ({"from_amount": "100.5"}, "整數"),
        ({"to_currency": "TWD"}, "不能一樣"),
        ({"to_amount": "0"}, "大於 0"),
        ({"date": None}, "日期"),
    ],
)
def test_validation(db, user, bank, kwargs, message):
    args = dict(kind="exchange", date=D1, form="spot", from_currency="TWD", from_amount="3000",
                to_currency="USD", to_amount="100", rate="", account_id=bank.id, note="")
    args.update(kwargs)
    with pytest.raises(ServiceError, match=message):
        fx.create(db, user.id, **args)


def test_funding_account_must_be_cash_or_bank(db, user, card):
    with pytest.raises(ServiceError, match="現金或銀行"):
        fx.create(db, user.id, kind="exchange", date=D1, form="spot", from_currency="TWD",
                  from_amount="3000", to_currency="USD", to_amount="100", rate="",
                  account_id=card.id, note="")


def test_rates_and_overview(db, user, bank):
    buy(db, user, bank, 30_000, 1000)
    assert fx.latest_rate(db, user.id, "USD")[0] == Decimal("30")  # 沒更新過時用換匯的匯率
    fx.set_rate(db, user.id, "USD", D3, "32.5")
    ov = fx.overview(db, user.id)
    [p] = ov.positions
    assert p.value == Decimal("32500") and p.unrealized == Decimal("2500")
    assert ov.total_value == Decimal("32500")


def test_balance_sheet_has_fx_group(db, user, bank):
    buy(db, user, bank, 30_000, 1000, date=D1)
    fx.set_rate(db, user.id, "USD", D3, "32")
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 2, 29))
    group = next(g for g in bs.assets if g.label == "外幣")
    assert group.subtotal == [30_000, 32_000] and group.accounts == [] and group.started == [True, True]
    # 銀行少了 30,000、外幣多了等值，所以 1 月淨值不變
    assert bs.net_worth[0] == 10_000


def test_bank_used_by_fx_cannot_be_deleted(db, user):
    bank = account_svc.create(db, user.id, "外幣用", AccountType.BANK, opening_balance=50_000, use_fx=True)
    buy(db, user, bank, 3_000, 100)
    with pytest.raises(ServiceError):
        account_svc.delete(db, user.id, bank.id)


def test_fx_pages(logged_in, db, user, bank):
    assert logged_in.get("/fx").status_code == 200
    assert "換匯" in logged_in.get("/fx/new", headers={"HX-Request": "true"}).text
    r = logged_in.post("/fx", headers={"HX-Request": "true"}, data={
        "kind": "exchange", "date": "2024-01-10", "form": "spot", "from_currency": "TWD",
        "from_amount": "15,155", "to_currency": "USD", "to_amount": "500", "rate": "30.311",
        "account_id": str(bank.id),
    })
    assert r.headers.get("HX-Redirect") == "/fx"
    page = logged_in.get("/fx?month=2024-01").text
    assert "TWD → USD" in page and "500" in page and "30.311" in page
    assert "TWD → USD" not in logged_in.get("/fx?month=2024-02").text  # 只顯示當月的紀錄

    r = logged_in.post("/fx", headers={"HX-Request": "true"}, data={
        "kind": "exchange", "date": "2024-01-11", "form": "spot", "from_currency": "USD",
        "from_amount": "9999", "to_currency": "TWD", "to_amount": "300000", "account_id": str(bank.id),
    })
    assert "只有" in r.text  # 錯誤顯示在表單裡

    r = logged_in.post("/fx/rate", headers={"HX-Request": "true"},
                       data={"currency": "USD", "date": "2024-02-01", "rate": "32"})
    assert r.headers.get("HX-Redirect") == "/fx"
    assert "16,000" in logged_in.get("/fx").text  # 500 × 32
    # 換匯不出現在明細
    assert "TWD → USD" not in logged_in.get("/transactions?month=2024-01&view=list").text



def test_month_stat(db, user, bank):
    buy(db, user, bank, 30_000, 1000, date=D1)
    fx.create(db, user.id, kind="interest", date=D2, form="spot", from_currency="", from_amount="",
              to_currency="USD", to_amount="10", rate="", account_id=None, note="")
    sell(db, user, bank, 500, 16_000, date=D3)  # 2 月賣出
    fx.set_rate(db, user.id, "USD", dt.date(2024, 1, 31), "31")

    jan = fx.month_stat(db, user.id, 2024, 1, today=dt.date(2024, 3, 1))
    assert jan.count == 2 and jan.twd_in == 30_000 and jan.twd_out == 0
    assert jan.interest_twd == 310  # 10 USD × 月底匯率 31
    [usd] = jan.currencies
    assert usd.bought == Decimal("1000") and usd.interest == Decimal("10") and usd.end_qty == Decimal("1010")
    assert jan.end_value == 31_310

    feb = fx.month_stat(db, user.id, 2024, 2, today=dt.date(2024, 3, 1))
    assert feb.twd_out == 16_000 and feb.net_in == -16_000
    assert feb.realized > 0  # 平均成本約 29.7，賣在 32

    future = fx.month_stat(db, user.id, 2024, 6, today=dt.date(2024, 3, 1))
    assert future.end_value is None and future.count == 0

    year = fx.year_stats(db, user.id, 2024, today=dt.date(2024, 3, 1))
    assert [s.count for s in year[:3]] == [2, 1, 0]



def test_cash_can_fund_exchange(db, user):
    cash = account_svc.create(db, user.id, "現金", AccountType.CASH, opening_balance=5_000)
    fx.create(db, user.id, kind="exchange", date=D1, form="cash", from_currency="TWD",
              from_amount="3200", to_currency="USD", to_amount="100", rate="",
              account_id=cash.id, note="機場換現鈔")
    assert account_svc.balances(db, user.id)[cash.id] == 1_800


def test_bank_needs_use_fx(db, user):
    plain = account_svc.create(db, user.id, "一般帳戶", AccountType.BANK, opening_balance=50_000)
    fx_bank = account_svc.create(db, user.id, "外幣帳戶", AccountType.BANK, opening_balance=50_000,
                                 use_fx=True)
    args = dict(kind="exchange", date=D1, form="spot", from_currency="TWD", from_amount="3000",
                to_currency="USD", to_amount="100", rate="", note="")
    with pytest.raises(ServiceError, match="用於外匯"):
        fx.create(db, user.id, account_id=plain.id, **args)
    t = fx.create(db, user.id, account_id=fx_bank.id, **args)

    choices = {a.name for a in fx.funding_accounts(db, user.id)}
    assert "外幣帳戶" in choices and "一般帳戶" not in choices

    # 之後取消勾選：舊紀錄仍然可以修改，原本的帳戶保留在選項裡
    account_svc.update(db, user.id, fx_bank.id, use_fx=False)
    assert "外幣帳戶" in {a.name for a in fx.funding_accounts(db, user.id, keep_account_id=fx_bank.id)}
    fx.update(db, user.id, t.id, account_id=fx_bank.id, **{**args, "from_amount": "3100"})
    with pytest.raises(ServiceError, match="用於外匯"):
        fx.create(db, user.id, account_id=fx_bank.id, **args)


def test_use_fx_only_for_banks(db, user):
    card = account_svc.create(db, user.id, "卡", AccountType.CREDIT_CARD, use_fx=True)
    assert card.use_fx is False


def test_bank_form_has_fx_checkbox(logged_in, db, user):
    bank_form = logged_in.get("/accounts/new?type=bank").text
    cash_form = logged_in.get("/accounts/new?type=cash").text
    assert 'name="use_fx"' in bank_form and 'name="use_fx"' not in cash_form
    logged_in.post("/accounts/new", data={"name": "外幣戶", "type": "bank", "balance": "0", "use_fx": "1"})
    acc = account_svc.get_by_name(db, user.id, "外幣戶")
    assert acc.use_fx is True
    edit = logged_in.get(f"/accounts/{acc.id}/edit").text
    assert 'name="use_fx"' in edit and "checked" in edit.split('name="use_fx"', 1)[1][:80]
    logged_in.post(f"/accounts/{acc.id}", data={"name": "外幣戶", "balance": "0"})  # 取消勾選
    db.refresh(acc)
    assert acc.use_fx is False
