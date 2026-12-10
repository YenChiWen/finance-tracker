import io
import json

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app
from app.models import Account, AccountType, Category, Transaction, TxType
from app.services import accounts as account_svc
from app.services import portability
from app.services import users as user_svc
from app.services.common import ServiceError
from tests.conftest import PASSWORD


@pytest.fixture(autouse=True)
def _clean_versions():
    """版本存在備份資料夾，測試之間共用同一個資料夾，每個測試前清空。"""
    import shutil

    from app.config import get_settings

    shutil.rmtree(get_settings().backup_dir / "user-versions", ignore_errors=True)


@pytest.fixture
def client():
    auth._failures.clear()
    with TestClient(app) as c:
        yield c


def _seed(db, user, bank, card):
    food = db.query(Category).filter_by(user_id=user.id, name="飲食").first()
    sub = Category(user_id=user.id, kind=food.kind, parent_id=food.id, name="早餐")
    db.add(sub)
    db.flush()
    card.default_payment_account_id = bank.id
    import datetime as dt
    db.add(Transaction(user_id=user.id, date=dt.date(2026, 1, 2), type=TxType.EXPENSE,
                       amount=120, account_id=card.id, category_id=sub.id, note="蛋餅"))
    db.commit()
    return sub


def test_round_trip_to_other_user(db, user, other_user, bank, card):
    _seed(db, user, bank, card)
    data = json.loads(json.dumps(portability.export_user(db, user.id)))
    portability.import_user(db, other_user.id, data, "test")

    assert portability.counts(portability.export_user(db, other_user.id)) == portability.counts(data)
    tx = db.query(Transaction).filter_by(user_id=other_user.id).one()
    assert tx.account.user_id == other_user.id and tx.account.name == "玉山卡"
    assert tx.category.name == "早餐" and tx.category.parent.name == "飲食"
    assert tx.category.user_id == other_user.id
    new_card = db.query(Account).filter_by(user_id=other_user.id, name="玉山卡").one()
    assert db.get(Account, new_card.default_payment_account_id).name == "台新"
    # 原本的使用者不受影響
    assert db.query(Transaction).filter_by(user_id=user.id).count() == 1
    assert account_svc.balances(db, user.id)[bank.id] == 10_000


def test_versions_switch_without_new_entries(db, user, bank, card):
    _seed(db, user, bank, card)
    original = portability.counts(portability.export_user(db, user.id))
    empty = {"format": portability.FORMAT, "format_version": 1, "tables": {}}
    new_id = portability.import_user(db, user.id, empty, "空的")
    assert db.query(Transaction).filter_by(user_id=user.id).count() == 0

    versions = portability.list_versions(user.id)
    assert [(v["label"], v["active"]) for v in versions] == [("空的", True), ("原本的資料", False)]
    old_id = versions[1]["id"]
    assert versions[1]["transactions"] == 1

    # 在「空的」版本記一筆，切回原本再切回來，資料還在，版本數不變
    db.add(Account(user_id=user.id, name="空版本的帳戶", type=AccountType.BANK))
    db.commit()
    portability.switch_version(db, user.id, old_id)
    assert portability.counts(portability.export_user(db, user.id)) == original
    portability.switch_version(db, user.id, new_id)
    assert db.query(Account).filter_by(user_id=user.id, name="空版本的帳戶").count() == 1
    assert len(portability.list_versions(user.id)) == 2

    # 改用中的版本 → 什麼都不做
    portability.switch_version(db, user.id, new_id)
    assert len(portability.list_versions(user.id)) == 2


def test_rename_and_delete_version(db, user, bank):
    empty = {"format": portability.FORMAT, "format_version": 1, "tables": {}}
    portability.import_user(db, user.id, empty, "A")
    active, old = portability.list_versions(user.id)
    portability.rename_version(user.id, old["id"], "  舊的  ")
    assert portability.list_versions(user.id)[1]["label"] == "舊的"
    with pytest.raises(ServiceError):
        portability.delete_version(user.id, active["id"])
    portability.delete_version(user.id, old["id"])
    assert [v["label"] for v in portability.list_versions(user.id)] == ["A"]


def test_parse_rejects_bad_files():
    for raw in (b"not json", b"{}", json.dumps({"format": "x"}).encode()):
        with pytest.raises(ServiceError):
            portability.parse(raw)
    with pytest.raises(ServiceError):
        portability.parse(json.dumps({"format": portability.FORMAT, "format_version": 99, "tables": {}}).encode())


def test_version_id_is_validated(db, user):
    for bad in ("../../etc/passwd", "20260101-000000-000000"):
        with pytest.raises(ServiceError):
            portability.switch_version(db, user.id, bad)


def test_settings_export_import_switch(client, db, user, bank):
    client.post("/login", data={"username": "alice", "password": PASSWORD})
    r = client.get("/settings/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    exported = r.content

    db.add(Account(user_id=user.id, name="匯入後會消失", type=AccountType.BANK))
    db.commit()
    r = client.post("/settings/import", files={"file": ("舊系統.json", io.BytesIO(exported))}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert not db.query(Account).filter_by(user_id=user.id, name="匯入後會消失").count()

    page = client.get("/settings").text
    assert "舊系統" in page and "原本的資料" in page and "使用中" in page
    old = portability.list_versions(user.id)[1]["id"]
    r = client.post(f"/settings/versions/{old}/switch", follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.query(Account).filter_by(user_id=user.id, name="匯入後會消失").count() == 1
    client.post(f"/settings/versions/{old}/rename", data={"label": "我的"})
    assert "我的" in client.get("/settings").text


def test_admin_transfer_page(client, db, user, other_user, bank):
    user_svc.create_user(db, "boss", PASSWORD, is_admin=True)
    client.post("/login", data={"username": "boss", "password": PASSWORD})
    assert client.get("/admin/transfer").status_code == 200
    r = client.get("/admin-transfer/export")  # 預設第一個使用者 alice
    assert "台新" in r.text
    client.get(f"/admin-switch/{other_user.id}")
    r = client.post("/admin-transfer/import",
                    files={"file": ("x.json", io.BytesIO(r.content))}, follow_redirects=False)
    assert r.status_code == 303
    assert db.query(Account).filter_by(user_id=other_user.id, name="台新").count() == 1


def test_transfer_page_hidden_from_users(client, user):
    client.post("/login", data={"username": "alice", "password": PASSWORD})
    assert client.get("/admin/transfer").status_code in (403, 404)
    r = client.get("/admin-transfer/export", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_default_admin(db):
    admin = user_svc.ensure_default_admin(db)
    assert admin.is_admin and admin.username == "admin"
    assert user_svc.authenticate(db, "admin", "admin")
    assert user_svc.ensure_default_admin(db) is None


def test_round_trip_preserves_stock_rebates(db, user, other_user, bank):
    import datetime as dt
    from app.services import stock_rebates

    bank.use_stock = True
    db.commit()
    stock_rebates.create(db, user.id, account_id=bank.id, date=dt.date(2026, 2, 10), amount="350", note="2月折讓")
    stock_rebates.create(db, user.id, account_id=bank.id, date=dt.date(2026, 3, 10), amount="420", note="3月折讓")
    before_bal = account_svc.balances(db, user.id)[bank.id]

    data = json.loads(json.dumps(portability.export_user(db, user.id)))
    portability.import_user(db, other_user.id, data, "含折讓")

    assert stock_rebates.total(db, other_user.id) == 770
    new_bank = db.query(Account).filter_by(user_id=other_user.id, name="台新").one()
    assert account_svc.balances(db, other_user.id)[new_bank.id] == before_bal
