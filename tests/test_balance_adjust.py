"""資產負債表：手動調整月底餘額與股價。"""

import datetime as dt

import pytest

from app.services import accounts as account_svc
from app.services import reports, stocks
from app.services import transactions as tx_svc
from app.services.common import ServiceError

END = dt.date(2026, 10, 31)


def _bal(db, user, acc, day=END):
    return account_svc.balances(db, user.id, day).get(acc.id, 0)


def test_reconcile_bank_sets_month_end_and_reuses_entry(db, user, bank):
    before = _bal(db, user, bank)
    tx_svc.reconcile(db, user.id, bank.id, END, before + 300)
    assert _bal(db, user, bank) == before + 300
    # 同一天再調一次：改同一筆，不會多一筆
    tx_svc.reconcile(db, user.id, bank.id, END, before - 50)
    assert _bal(db, user, bank) == before - 50
    entry = tx_svc.reconcile_entry(db, user.id, bank.id, END)
    assert entry.amount == -50
    # 調回原本的數字：調整那筆被刪掉
    assert tx_svc.reconcile(db, user.id, bank.id, END, before) is None
    assert tx_svc.reconcile_entry(db, user.id, bank.id, END) is None
    assert _bal(db, user, bank) == before
    # 之後的月份接著調整後的金額
    tx_svc.reconcile(db, user.id, bank.id, END, before + 1000)
    assert _bal(db, user, bank, dt.date(2026, 11, 30)) == before + 1000


def test_reconcile_card_takes_amount_owed(db, user, card):
    owed = -_bal(db, user, card)
    tx_svc.reconcile(db, user.id, card.id, END, owed + 500)
    assert -_bal(db, user, card) == owed + 500


def test_reconcile_rejects_bad_input(db, user, bank):
    with pytest.raises(ServiceError):
        tx_svc.reconcile(db, user.id, bank.id, END, "abc")
    with pytest.raises(ServiceError):
        tx_svc.reconcile(db, user.id, bank.id, None, "1")


def test_balance_sheet_lines_are_editable(db, user, bank):
    sheet = reports.balance_sheet(db, user.id, 2026, today=dt.date(2026, 12, 5))
    line = next(l for g in sheet.assets for l in g.accounts if l.label == bank.name)
    assert line.edit == f"account_id={bank.id}"
    assert sheet.ends[-1] == dt.date(2026, 12, 5)


def test_holdings_at_uses_month_end_price(db, user, bank):
    bank.use_stock = True
    db.commit()
    stocks.create(db, user.id, kind="buy", date=dt.date(2026, 9, 1), account_id=bank.id, symbol="2330",
                  name="台積電", shares="1000", price="1000", fee="", tax="", amount="", note="")
    stocks.set_price(db, user.id, "2330", END, "1200")
    [h] = stocks.holdings_at(db, user.id, END)
    assert (h.symbol, h.shares, h.price, h.price_date, h.value) == ("2330", 1000, 1200, END, 1_200_000)
    # 9 月底還沒有月底股價：用最近一次的價格（買進那天的成交價）
    [h] = stocks.holdings_at(db, user.id, dt.date(2026, 9, 30))
    assert (h.price, h.price_date) == (1000, dt.date(2026, 9, 1))


def test_balance_reconcile_htmx_error_returns_200(db, user, bank):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app
    from tests.conftest import PASSWORD

    auth._failures.clear()
    with TestClient(app) as client:
        client.post("/login", data={"username": "alice", "password": PASSWORD})
        r = client.post(
            "/reports/balance/reconcile",
            data={"account_id": str(bank.id), "date": END.isoformat(), "value": "bad", "note": ""},
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200 and "alert-error" in r.text


def test_balance_prices_batch_is_atomic(db, user, bank):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app
    from tests.conftest import PASSWORD

    bank.use_stock = True
    db.commit()
    stocks.create(db, user.id, kind="buy", date=dt.date(2026, 9, 1), account_id=bank.id, symbol="2330",
                  name="台積電", shares="1000", price="1000", fee="", tax="", amount="", note="")
    stocks.create(db, user.id, kind="buy", date=dt.date(2026, 9, 1), account_id=bank.id, symbol="0050",
                  name="台灣50", shares="1000", price="150", fee="", tax="", amount="", note="")

    auth._failures.clear()
    with TestClient(app) as client:
        client.post("/login", data={"username": "alice", "password": PASSWORD})
        # 第一檔合法、第二檔格式錯誤：全部不應寫入，且 HTMX 回 200 顯示錯誤
        r = client.post(
            "/reports/balance/prices",
            data={"date": END.isoformat(), "price_2330": "1200", "price_0050": "not-a-number"},
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200 and "alert-error" in r.text

    by_sym = {h.symbol: h for h in stocks.holdings_at(db, user.id, END)}
    assert by_sym["2330"].price == 1000  # 沒有被部分寫入 1200
