import pytest
from fastapi.testclient import TestClient

from app import admin, auth
from app.config import get_settings
from app.main import app
from tests.conftest import PASSWORD


@pytest.fixture
def client():
    auth._failures.clear()
    with TestClient(app) as c:
        yield c


def test_admin_requires_login(client):
    r = client.get("/admin/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_admin_lists_and_edits(client, user, bank):
    client.post("/login", data={"username": "alice", "password": PASSWORD})
    r = client.get("/admin/account/list")
    assert r.status_code == 200 and "台新" in r.text
    # 使用者表不顯示密碼雜湊
    r = client.get(f"/admin/user/details/{user.id}")
    assert r.status_code == 200 and "pbkdf2" not in r.text and "argon" not in r.text

    admin._last_backup = 0.0
    r = client.get(f"/admin/account/edit/{bank.id}")
    assert r.status_code == 200
    admin._backup_before_change()
    assert list((get_settings().backup_dir / "admin").glob("finance-*.db"))
