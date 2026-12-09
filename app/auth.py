"""登入狀態與防止暴力破解。

登入後把 user_id 存在簽章過的 session cookie（SameSite=Lax，其他網站無法帶著它送出表單）。
"""

import time
from collections import defaultdict

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User

MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60

_failures: dict[str, list[float]] = defaultdict(list)


class LoginRequired(Exception):
    """未登入時拋出，由 main.py 轉成導向登入頁。"""


class AdminOnly(Exception):
    """管理員帳號不能記帳，由 main.py 轉成導向 /admin。"""


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.session.get("user_id")
    user = db.get(User, user_id) if user_id else None
    if user is None:
        request.session.clear()
        raise LoginRequired()
    if user.is_admin:
        raise AdminOnly()
    return user


def is_locked(username: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _failures[username] if now - t < LOCKOUT_SECONDS]
    _failures[username] = recent
    return len(recent) >= MAX_FAILURES


def record_failure(username: str) -> None:
    _failures[username].append(time.monotonic())


def clear_failures(username: str) -> None:
    _failures.pop(username, None)
