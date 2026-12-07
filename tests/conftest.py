import os
import tempfile
from pathlib import Path

# 測試用獨立的資料庫，必須在載入 app 之前設定
_tmp = Path(tempfile.mkdtemp(prefix="finance-test-"))
os.environ["FINANCE_DATABASE_PATH"] = str(_tmp / "test.db")
os.environ["FINANCE_BACKUP_DIR"] = str(_tmp / "backups")
os.environ["FINANCE_SECRET_KEY"] = "test-secret"
os.environ["FINANCE_AUTO_MARKET_UPDATE"] = "0"  # 測試不連網

import pytest  # noqa: E402

from app.db import Base, get_engine, session_factory  # noqa: E402
from app.models import AccountType  # noqa: E402
from app.services import accounts as account_svc  # noqa: E402
from app.services import users as user_svc  # noqa: E402

PASSWORD = "correct-horse-1"


@pytest.fixture(autouse=True)
def clean_db():
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield


@pytest.fixture
def db():
    with session_factory()() as session:
        yield session


@pytest.fixture
def user(db):
    return user_svc.create_user(db, "alice", PASSWORD, "Alice")


@pytest.fixture
def other_user(db):
    return user_svc.create_user(db, "bob", PASSWORD, "Bob")


@pytest.fixture
def bank(db, user):
    return account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=10_000)


@pytest.fixture
def card(db, user):
    return account_svc.create(db, user.id, "玉山卡", AccountType.CREDIT_CARD)
