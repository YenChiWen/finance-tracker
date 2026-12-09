import pytest
from fastapi.testclient import TestClient

from app import admin, auth
from app.config import get_settings
from app.main import app
from app.models import AccountType
from app.services import accounts as account_svc
from app.services import users as user_svc
from tests.conftest import PASSWORD


@pytest.fixture
def client():
    auth._failures.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def boss(db):
    return user_svc.create_user(db, "boss", PASSWORD, "管理員", is_admin=True)


@pytest.fixture
def bob_bank(db, other_user):
    return account_svc.create(db, other_user.id, "Bob的銀行", AccountType.BANK)


def login(client, name):
    return client.post("/login", data={"username": name, "password": PASSWORD}, follow_redirects=False)


def test_admin_requires_login(client):
    r = client.get("/admin/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_user_sees_only_own_rows(client, user, bank, bob_bank):
    login(client, "alice")
    r = client.get("/admin/account/list")
    assert r.status_code == 200 and "台新" in r.text and "Bob的銀行" not in r.text
    assert client.get(f"/admin/account/details/{bob_bank.id}").status_code == 404
    assert client.get(f"/admin/account/edit/{bob_bank.id}").status_code == 404
    assert "Bob的銀行" not in client.get("/admin/account/export/csv").text
    # 下拉選單也只有自己的帳戶
    r = client.get("/admin/transaction/create")
    assert r.status_code == 200 and "Bob的銀行" not in r.text
    # 看不到使用者表
    assert client.get("/admin/user/list").status_code in (403, 404)


def test_user_cannot_delete_others(client, user, bob_bank, db):
    login(client, "alice")
    client.delete(f"/admin/account/delete?pks={bob_bank.id}")
    db.expire_all()
    from app.models import Account
    assert db.get(Account, bob_bank.id) is not None


def test_admin_tabs_and_scope(client, boss, user, bank, bob_bank, other_user):
    r = login(client, "boss")
    assert r.headers["location"] == "/admin/"
    # 不能記帳
    r = client.get("/transactions", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/"
    # 預設看第一個使用者（alice）
    r = client.get("/admin/account/list")
    assert "台新" in r.text and "Bob的銀行" not in r.text and "Alice" in r.text and "Bob" in r.text
    # 切到 bob
    r = client.get(f"/admin-switch/{other_user.id}?next=/admin/account/list", follow_redirects=False)
    assert r.headers["location"] == "/admin/account/list"
    r = client.get("/admin/account/list")
    assert "Bob的銀行" in r.text and "台新" not in r.text
    # 管理員看得到使用者表，但沒有密碼
    r = client.get("/admin/user/list")
    assert r.status_code == 200 and "alice" in r.text and "pbkdf2" not in r.text
    # 不能切到管理員自己，也不能跳到站外
    r = client.get(f"/admin-switch/{boss.id}?next=https://evil.example", follow_redirects=False)
    assert r.headers["location"] == "/admin/"


def test_admin_create_assigns_selected_user(client, boss, user, other_user, db):
    login(client, "boss")
    client.get(f"/admin-switch/{other_user.id}")
    r = client.post("/admin/account/create", data={"name": "新帳戶", "type": "bank", "currency": "TWD",
                                                     "opening_balance": "0", "opening_date": "2026-01-01"})
    from app.models import Account
    acc = db.query(Account).filter_by(name="新帳戶").first()
    assert acc is not None, r.text[-2000:]
    assert acc.user_id == other_user.id


def test_non_admin_switch_ignored(client, user):
    login(client, "alice")
    r = client.get("/admin-switch/1", follow_redirects=False)
    assert r.headers["location"] == "/login"


def test_backup_before_change(client, user, bank):
    admin._last_backup = 0.0
    admin._backup_before_change()
    assert list((get_settings().backup_dir / "admin").glob("finance-*.db"))


def test_admin_delete_blocked_when_sale_needs_buy(client, user, db):
    """從資料庫頁刪股票買進也要檢查：後面的賣出不夠就不能刪，並且把原因帶回列表頁。"""
    import datetime as dt

    from app.models import StockTrade
    from app.services import stocks

    broker = account_svc.create(db, user.id, "交割戶", AccountType.BANK, use_stock=True)
    kw = dict(account_id=broker.id, symbol="2330", name="", fee="", tax="", amount="", note="")
    buy = stocks.create(db, user.id, kind="buy", date=dt.date(2024, 1, 10), shares="100", price="100", **kw)
    stocks.create(db, user.id, kind="sell", date=dt.date(2024, 1, 20), shares="50", price="110", **kw)
    login(client, "alice")
    r = client.delete(f"/admin/stock-trade/delete?pks={buy.id}")
    assert "error=" in r.text
    db.expire_all()
    assert db.get(StockTrade, buy.id) is not None
    r = client.get("/admin/stock-trade/list?error=" + "不能刪除")
    assert "alert(" in r.text


def test_admin_edit_blocked_when_sale_needs_buy(client, user, db):
    """從資料庫頁把買進股數改少，後面的賣出不夠就不能存；新增超賣的賣出也一樣。"""
    import datetime as dt

    from app.models import StockTrade
    from app.services import stocks

    broker = account_svc.create(db, user.id, "交割戶", AccountType.BANK, use_stock=True)
    kw = dict(account_id=broker.id, symbol="2330", name="", fee="", tax="", amount="", note="")
    buy = stocks.create(db, user.id, kind="buy", date=dt.date(2024, 1, 10), shares="100", price="100", **kw)
    stocks.create(db, user.id, kind="sell", date=dt.date(2024, 1, 20), shares="50", price="110", **kw)
    login(client, "alice")
    form = {"date": "2024-01-10", "kind": "buy", "account": str(broker.id), "symbol": "2330", "name": "",
            "shares": "10", "price": "100", "fee": "0", "tax": "0", "amount": "1000", "note": ""}
    r = client.post(f"/admin/stock-trade/edit/{buy.id}", data=form)
    assert r.status_code == 400 and "不能存檔" in r.text
    db.expire_all()
    assert db.get(StockTrade, buy.id).shares == 100
    # 改成合理的股數可以存
    r = client.post(f"/admin/stock-trade/edit/{buy.id}", data={**form, "shares": "80"}, follow_redirects=False)
    assert r.status_code == 302
    db.expire_all()
    assert db.get(StockTrade, buy.id).shares == 80
    # 新增一筆超賣的賣出也會擋
    r = client.post("/admin/stock-trade/create", data={**form, "kind": "sell", "date": "2024-02-01", "shares": "999"})
    assert r.status_code == 400 and "不能存檔" in r.text
