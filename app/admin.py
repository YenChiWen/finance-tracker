"""資料庫管理頁（/admin）：直接瀏覽、搜尋、修改每張資料表。

用 SQLAdmin，沿用網站本身的登入狀態。直接改資料表會繞過一般頁面的檢查，
所以每次修改前會自動備份（同一段時間只備份一次），存在 backups/admin/。
"""

import time

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend

from app import models as m
from app.config import get_settings
from app.db import get_engine, session_factory
from app.services.backup import backup_database

BACKUP_INTERVAL = 10 * 60  # 秒；10 分鐘內連續修改只備份一次
_last_backup = 0.0


def _backup_before_change() -> None:
    global _last_backup
    now = time.monotonic()
    if _last_backup and now - _last_backup < BACKUP_INTERVAL:
        return
    s = get_settings()
    if s.database_path.exists():
        backup_database(s.database_path, s.backup_dir / "admin", keep=20)
    _last_backup = now


class _SiteLogin(AuthenticationBackend):
    """沿用網站的 session（main.py 的 SessionMiddleware），不另外登入。"""

    def __init__(self) -> None:
        super().__init__(secret_key="unused")
        self.middlewares = []  # 不要讓 SQLAdmin 自己的 SessionMiddleware 蓋掉網站的 session

    async def login(self, request: Request) -> bool:
        return False

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request):
        if request.session.get("user_id"):
            return True
        return RedirectResponse("/login", status_code=303)


class _Base(ModelView):
    column_default_sort = ("id", True)
    page_size = 50
    page_size_options = [25, 50, 100, 500]
    can_export = True
    form_excluded_columns = ["created_at", "updated_at"]

    async def on_model_change(self, data, model, is_created, request) -> None:
        _backup_before_change()

    async def on_model_delete(self, model, request) -> None:
        _backup_before_change()


def _columns(model) -> list:
    """照資料表的欄位順序；外鍵欄位（xxx_id）換成關聯物件，顯示名稱而不是編號。"""
    from sqlalchemy import inspect

    mapper = inspect(model)
    by_fk = {}
    for rel in mapper.relationships:
        if rel.direction.name == "MANYTOONE":
            for col in rel.local_columns:
                by_fk.setdefault(col.key, rel.key)
    cols, seen = [], set()
    for col in model.__table__.columns:
        key = by_fk.get(col.key, col.key)
        if key in seen or col.key in ("created_at", "updated_at", "password_hash"):
            continue
        seen.add(key)
        cols.append(key)
    return cols


def _view(model, label: str, icon: str, searchable: list[str] | None = None, **extra) -> type:
    from sqlalchemy import inspect

    # 「一對多」的子項目（例如貸款底下的繳款）不放進表單，避免存檔時不小心解除關聯
    children = [r.key for r in inspect(model).relationships if r.direction.name != "MANYTOONE"]
    attrs = {
        "column_list": _columns(model),
        "form_excluded_columns": ["created_at", "updated_at", *children],
        "name": label,
        "name_plural": label,
        "icon": icon,
        "column_searchable_list": searchable or [],
        **extra,
    }
    return type(f"{model.__name__}Admin", (_Base,), attrs, model=model)


VIEWS = [
    _view(m.Transaction, "明細", "fa-solid fa-book", ["note"],
          column_sortable_list=["id", "date", "amount", "type"], column_default_sort=("date", True)),
    _view(m.Account, "帳戶", "fa-solid fa-credit-card", ["name"]),
    _view(m.Category, "分類", "fa-solid fa-tags", ["name"]),
    _view(m.FxTrade, "外匯交易", "fa-solid fa-coins"),
    _view(m.FxRate, "外匯匯率", "fa-solid fa-chart-line"),
    _view(m.StockTrade, "股票交易", "fa-solid fa-arrow-trend-up"),
    _view(m.StockPrice, "股價", "fa-solid fa-chart-area"),
    _view(m.StockPledge, "股票質押", "fa-solid fa-handshake"),
    _view(m.StockPledgeEvent, "質押事件", "fa-solid fa-list"),
    _view(m.Property, "不動產", "fa-solid fa-house", ["name"]),
    _view(m.PropertyValue, "不動產估價", "fa-solid fa-scale-balanced"),
    _view(m.Loan, "貸款", "fa-solid fa-building-columns", ["name"]),
    _view(m.LoanPayment, "貸款繳款", "fa-solid fa-receipt"),
    # 使用者：只能看，不顯示密碼雜湊；改密碼請用 python -m app.cli
    _view(m.User, "使用者", "fa-solid fa-user",
          column_list=["id", "username"], column_details_exclude_list=["password_hash"],
          can_create=False, can_edit=False, can_delete=False),
]


def mount_admin(app: FastAPI) -> Admin:
    admin = Admin(
        app,
        engine=get_engine(),
        session_maker=session_factory(),
        authentication_backend=_SiteLogin(),
        title="記帳資料庫",
        base_url="/admin",
    )
    for view in VIEWS:
        admin.add_view(view)
    return admin
