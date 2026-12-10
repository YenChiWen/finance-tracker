"""資料庫管理頁（/admin）：直接瀏覽、搜尋、修改每張資料表。

用 SQLAdmin，沿用網站本身的登入狀態。直接改資料表會繞過一般頁面的檢查，
所以每次修改前會自動備份（同一段時間只備份一次），存在 backups/admin/。

看得到誰的資料：
- 一般使用者：只有自己的資料，也看不到「使用者」表。
- 管理員：上方頁籤切換要看哪個使用者（選擇存在 session 的 admin_uid），
  另外可以看「使用者」表。管理員自己沒有帳本，不能進記帳頁面。
"""

import time
from contextvars import ContextVar
from urllib.parse import quote
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from sqladmin import Admin, BaseView, ModelView, expose
from sqladmin.authentication import AuthenticationBackend
from sqladmin.forms import ModelConverter
from sqlalchemy import func, select

from app import models as m
from app.config import get_settings
from app.db import get_engine, session_factory
from app.services import portability
from app.services.backup import backup_database
from app.services.common import ServiceError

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


# 這次請求「看的是哪個使用者的資料」；None 表示什麼都看不到
_scope_uid: ContextVar[int | None] = ContextVar("admin_scope_uid", default=None)
_NOBODY = -1


def _scope() -> int:
    uid = _scope_uid.get()
    return _NOBODY if uid is None else uid


def _resolve(request: Request) -> bool:
    """查出登入者與要看的使用者，存到 request.state 和 _scope_uid。沒登入回傳 False。"""
    uid = request.session.get("user_id")
    if not uid:
        return False
    with session_factory()() as db:
        me = db.get(m.User, uid)
        if me is None:
            request.session.clear()
            return False
        users = []
        if me.is_admin:
            users = [
                (u.id, u.display_name or u.username)
                for u in db.scalars(select(m.User).where(m.User.is_admin.is_(False)).order_by(m.User.id))
            ]
    if me.is_admin:
        ids = [u[0] for u in users]
        scope = request.session.get("admin_uid")
        if scope not in ids:
            scope = ids[0] if ids else None
    else:
        scope = me.id
    request.state.ft_is_admin = me.is_admin
    request.state.ft_users = users
    request.state.ft_scope = scope
    _scope_uid.set(scope)
    return True


def is_admin_request(request: Request) -> bool:
    return bool(getattr(request.state, "ft_is_admin", False))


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
        if _resolve(request):
            return True
        return RedirectResponse("/login", status_code=303)


class _ScopedConverter(ModelConverter):
    """表單裡的下拉選單（帳戶、分類…）只列出目前使用者的資料。"""

    async def _prepare_select_options(self, prop, session_maker):
        target = prop.mapper.class_
        stmt = select(target)
        if "user_id" in target.__table__.c:
            stmt = stmt.where(target.user_id == _scope())
        with session_maker() as session:
            objects = session.execute(stmt).scalars().unique().all()
        return [(str(self._get_identifier_value(obj)), str(obj)) for obj in objects]


class _Base(ModelView):
    column_default_sort = ("id", True)
    page_size = 50
    page_size_options = [25, 50, 100, 500]
    can_export = True
    form_excluded_columns = ["created_at", "updated_at"]

    form_converter = _ScopedConverter

    # ── 只看得到目前使用者的資料 ──
    def _own(self, stmt):
        return stmt.where(self.model.user_id == _scope())

    def list_query(self, request: Request):
        return self._own(super().list_query(request))

    def count_query(self, request: Request):
        return self._own(super().count_query(request))

    def details_query(self, request: Request):
        return self._own(super().details_query(request))

    def form_edit_query(self, request: Request):
        return self._own(super().form_edit_query(request))

    async def get_object_for_delete(self, value):
        return await self._get_object_by_pk(self._own(self._stmt_by_identifier(value)))

    async def on_model_change(self, data, model, is_created, request) -> None:
        if _scope() == _NOBODY:
            raise ValueError("沒有可以操作的使用者")
        if is_created:
            model.user_id = _scope()
        _backup_before_change()

    async def on_model_delete(self, model, request) -> None:
        _backup_before_change()

    async def insert_model(self, request: Request, data: dict):
        if self.model not in _CHECKED_ON_DELETE:
            return await super().insert_model(request, data)
        return self._save_checked(request, data, None)

    async def update_model(self, request: Request, pk, data: dict):
        if self.model not in _CHECKED_ON_DELETE:
            return await super().update_model(request, pk, data)
        return self._save_checked(request, data, pk)

    def _save_checked(self, request: Request, data: dict, pk):
        """新增或修改股票、外匯、申購、質押：存之前重算一次持股，賣超過持有量就擋下（和記帳頁一樣）。"""
        from sqladmin._queries import Query

        if _scope() == _NOBODY:
            raise ValueError("沒有可以操作的使用者")
        with session_factory()(expire_on_commit=False) as db:
            if pk is None:
                obj = self.model()
            else:
                obj = db.get(self.model, int(pk))
                if obj is None or obj.user_id != _scope():
                    raise ValueError("找不到這筆資料")
            _backup_before_change()
            obj = Query(self)._set_attributes_sync(db, obj, data)
            obj.user_id = _scope()
            db.add(obj)
            try:
                _check_holdings(db, obj.user_id)
            except ServiceError as exc:
                db.rollback()
                raise ValueError(f"不能存檔：存了之後{exc}") from exc
            db.commit()
            return obj

    async def delete_model(self, request: Request, pk) -> None:
        # 股票、外匯、申購、質押：刪掉之後重算一次，後面的賣出或質押不夠就擋下（和記帳頁一樣）
        if self.model not in _CHECKED_ON_DELETE:
            return await super().delete_model(request, pk)
        with session_factory()() as db:
            obj = db.get(self.model, int(pk))
            if obj is None or obj.user_id != _scope():
                raise ValueError("找不到這筆資料")
            _backup_before_change()
            db.delete(obj)
            try:
                _check_holdings(db, obj.user_id)
            except ServiceError as exc:
                db.rollback()
                raise ValueError(f"不能刪除：刪掉之後{exc}") from exc
            db.commit()


def _check_holdings(db, user_id: int) -> None:
    from app.services import fx, stocks

    db.flush()
    stocks._check_book(db, user_id)
    fx._check_book(db, user_id)


_CHECKED_ON_DELETE = (m.StockTrade, m.FxTrade, m.StockSubscription, m.StockPledge, m.StockPledgeEvent)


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
        if key in seen or col.key in ("created_at", "updated_at", "password_hash", "user_id"):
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
        "form_excluded_columns": ["created_at", "updated_at", "user_id", "user", *children],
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
    _view(m.StockDeposit, "股票入金", "fa-solid fa-piggy-bank"),
    _view(m.StockSubscription, "股票申購", "fa-solid fa-ticket"),
    _view(m.StockRebate, "手續費折讓", "fa-solid fa-rotate-left"),
    _view(m.RecurringRule, "固定收支", "fa-solid fa-repeat", ["name"]),
    _view(m.Shortcut, "快捷鍵", "fa-solid fa-bolt", ["name"]),
]


class _UserAdmin(ModelView, model=m.User):
    """使用者表：只有管理員看得到，而且只能看；改密碼、建帳號請用 python -m app.cli。"""

    name = name_plural = "使用者"
    icon = "fa-solid fa-user"
    column_list = ["id", "username", "display_name", "is_admin"]
    column_details_list = ["id", "username", "display_name", "is_admin", "created_at"]
    can_create = can_edit = can_delete = False
    can_export = False

    def is_visible(self, request: Request) -> bool:
        return is_admin_request(request)

    def is_accessible(self, request: Request) -> bool:
        return is_admin_request(request)


VIEWS.append(_UserAdmin)


class _TransferAdmin(BaseView):
    """管理員：匯出／匯入目前頁籤那位使用者的資料，以及還原被取代的資料。"""

    name = "匯出／匯入"
    identity = "transfer"
    icon = "fa-solid fa-right-left"

    def is_visible(self, request: Request) -> bool:
        return is_admin_request(request)

    def is_accessible(self, request: Request) -> bool:
        return is_admin_request(request)

    async def _render(self, request: Request, error: str | None = None, saved: str | None = None):
        uid = request.state.ft_scope
        label = dict(request.state.ft_users).get(uid, "")
        context = {
            "title": "匯出／匯入",
            "subtitle": label,
            "uid": uid,
            "label": label,
            "versions": portability.list_versions(uid) if uid else [],
            "error": error,
            "saved": saved,
        }
        return await self.templates.TemplateResponse(request, "transfer.html", context)

    @expose("/transfer", methods=["GET"], identity="transfer")
    async def page(self, request: Request):
        saved = {"import": "已匯入並開始使用，原本的資料存在下方版本", "switch": "已切換版本",
                 "rename": "標籤已更新", "delete": "版本已刪除"}
        return await self._render(
            request,
            error=request.query_params.get("error"),
            saved=saved.get(request.query_params.get("saved", "")),
        )


def mount_admin(app: FastAPI) -> Admin:
    admin = Admin(
        app,
        engine=get_engine(),
        session_maker=session_factory(),
        authentication_backend=_SiteLogin(),
        title="記帳資料庫",
        base_url="/admin",
        templates_dir=str(Path(__file__).parent / "templates" / "admin"),
    )
    for view in VIEWS:
        admin.add_view(view)
    admin.add_base_view(_TransferAdmin)
    return admin


def switch_user(request: Request, uid: int) -> RedirectResponse:
    """管理員切換頁籤：記住要看哪個使用者，回到同一張表的列表。"""
    if not _resolve(request) or not is_admin_request(request):
        return RedirectResponse("/login", status_code=303)
    if uid in [u[0] for u in request.state.ft_users]:
        request.session["admin_uid"] = uid
    back = request.query_params.get("next", "")
    if not (back.startswith("/admin/") and "//" not in back):
        back = "/admin/"
    return RedirectResponse(back, status_code=303)


# ── 管理員匯出／匯入（掛在主程式上；SQLAdmin 的自訂頁只放畫面） ──

def _admin_scope(request: Request) -> int | None:
    if not _resolve(request) or not is_admin_request(request):
        raise PermissionError
    return request.state.ft_scope


def _guard(handler):
    async def wrapper(request: Request):
        try:
            uid = _admin_scope(request)
        except PermissionError:
            return RedirectResponse("/login", status_code=303)
        try:
            if not uid:
                raise ServiceError("沒有可以操作的使用者")
            return await handler(request, uid)
        except ServiceError as exc:
            return RedirectResponse(f"/admin/transfer?error={quote(str(exc))}", status_code=303)

    wrapper.__name__ = handler.__name__  # 不用 functools.wraps：FastAPI 會照原函式的參數要求 uid
    return wrapper


@_guard
async def transfer_export(request: Request, uid: int):
    import json

    from fastapi.responses import Response

    with session_factory()() as db:
        user = db.get(m.User, uid)
        data = portability.export_user(db, uid)
        filename = portability.export_filename(user)
    return Response(
        json.dumps(data, ensure_ascii=False, indent=1),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@_guard
async def transfer_import(request: Request, uid: int):
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        raise ServiceError("請選擇檔案")
    data = portability.parse(await upload.read())
    label = str(form.get("label") or "").strip() or (upload.filename or "").rsplit(".", 1)[0] or "匯入的資料"
    with session_factory()() as db:
        portability.import_user(db, uid, data, label)
    return RedirectResponse("/admin/transfer?saved=import", status_code=303)


@_guard
async def transfer_version(request: Request, uid: int):
    vid, op = request.path_params["vid"], request.path_params["op"]
    if op == "switch":
        with session_factory()() as db:
            portability.switch_version(db, uid, vid)
    elif op == "rename":
        form = await request.form()
        portability.rename_version(uid, vid, str(form.get("label") or ""))
    elif op == "delete":
        portability.delete_version(uid, vid)
    else:
        raise ServiceError("不支援的操作")
    return RedirectResponse(f"/admin/transfer?saved={op}", status_code=303)


def add_transfer_routes(app: FastAPI) -> None:
    app.add_api_route("/admin-transfer/export", transfer_export, methods=["GET"], include_in_schema=False)
    app.add_api_route("/admin-transfer/import", transfer_import, methods=["POST"], include_in_schema=False)
    app.add_api_route("/admin-transfer/versions/{vid}/{op}", transfer_version, methods=["POST"], include_in_schema=False)
