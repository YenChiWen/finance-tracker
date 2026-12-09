"""使用者與密碼。密碼用標準函式庫的 scrypt 雜湊，不需要額外套件。"""

import base64
import json
import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User
from app.nav import MAX_NAV, NAV_BY_KEY, NAV_ITEMS
from app.services import categories
from app.services.common import ServiceError

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(digest_b64)
    actual = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return hmac.compare_digest(actual, expected)


def get_by_username(db: Session, username: str) -> User | None:
    return db.scalar(select(User).where(User.username == username))


def create_user(
    db: Session,
    username: str,
    password: str,
    display_name: str = "",
    seed: bool = True,
    is_admin: bool = False,
) -> User:
    username = username.strip()
    if not username:
        raise ServiceError("請輸入帳號")
    if len(password) < 8:
        raise ServiceError("密碼至少 8 個字元")
    if get_by_username(db, username):
        raise ServiceError(f"帳號 {username} 已存在")
    user = User(
        username=username,
        password_hash=hash_password(password),
        display_name=display_name or username,
        is_admin=is_admin,
    )
    db.add(user)
    db.flush()
    if seed and not is_admin:
        categories.seed_defaults(db, user.id)
    db.commit()
    return user


def set_password(db: Session, user: User, password: str) -> None:
    if len(password) < 8:
        raise ServiceError("密碼至少 8 個字元")
    user.password_hash = hash_password(password)
    db.commit()


def authenticate(db: Session, username: str, password: str) -> User | None:
    user = get_by_username(db, username.strip())
    if user and verify_password(password, user.password_hash):
        return user
    # 帳號不存在時也做一次雜湊，避免從回應時間猜出帳號是否存在
    if user is None:
        hash_password(password)
    return None


def set_nav(db: Session, user: User, keys: list[str]) -> list[str]:
    """設定導覽列要顯示哪些項目。可以全部關掉：所有功能都能從「設定 → 管理」進去。"""
    chosen = [item.key for item in NAV_ITEMS if item.key in set(keys)]
    unknown = set(keys) - set(NAV_BY_KEY)
    if unknown:
        raise ServiceError("有不認得的項目")
    if len(chosen) > MAX_NAV:
        raise ServiceError(f"最多選 {MAX_NAV} 個")
    prefs = user.prefs
    prefs["nav"] = chosen
    user.preferences = json.dumps(prefs, ensure_ascii=False)
    db.commit()
    return chosen


def change_password(db: Session, user: User, current: str, new: str, confirm: str) -> None:
    if not verify_password(current, user.password_hash):
        raise ServiceError("目前的密碼不正確")
    if new != confirm:
        raise ServiceError("兩次輸入的新密碼不同")
    set_password(db, user, new)


DEFAULT_ADMIN = "admin"


def ensure_default_admin(db: Session) -> User | None:
    """還沒有任何管理員時，建立預設管理員 admin / admin（密碼請盡快用 python -m app.cli set-password admin 改掉）。

    帳號 admin 已經被一般使用者用掉時不建立。回傳新建立的管理員，沒有建立則回傳 None。
    """
    from sqlalchemy import select

    if db.scalar(select(User.id).where(User.is_admin.is_(True)).limit(1)) is not None:
        return None
    if get_by_username(db, DEFAULT_ADMIN):
        return None
    user = User(
        username=DEFAULT_ADMIN,
        password_hash=hash_password(DEFAULT_ADMIN),
        display_name="管理員",
        is_admin=True,
    )
    db.add(user)
    db.commit()
    return user
