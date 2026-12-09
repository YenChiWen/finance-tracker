from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import CategoryKind, Transaction, User
from app.services import categories as category_svc
from app.services.common import ServiceError
from app.web import done, opt_int, templates

router = APIRouter(prefix="/categories")

KIND_LABELS = {CategoryKind.EXPENSE: "支出", CategoryKind.INCOME: "收入"}


def _kind(value: str | None) -> str:
    return CategoryKind.INCOME.value if value == CategoryKind.INCOME else CategoryKind.EXPENSE.value


def _list_url(kind: str) -> str:
    return f"/categories?kind={kind}"


def _sheet(request: Request, template: str, ctx: dict):
    ctx.setdefault("error", None)
    ctx["icons"] = category_svc.ICON_CHOICES
    ctx["kind_labels"] = KIND_LABELS
    return templates.TemplateResponse(request, template, ctx)


@router.get("")
def categories_page(
    request: Request,
    kind: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    kind = _kind(kind)
    full = category_svc.tree(db, user.id, kind)
    tx_count = db.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.user_id == user.id)
    )
    return templates.TemplateResponse(
        request,
        "categories.html",
        {
            "user": user,
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "active_tree": [(t, subs) for t, subs in full if t.is_active],
            "inactive_tree": [(t, subs) for t, subs in full if not t.is_active],
            "usage": category_svc.usage_counts(db, user.id, live_only=True),
            "usage_all": category_svc.usage_counts(db, user.id),
            "can_reset": tx_count == 0,
        },
    )


@router.get("/{category_id}/recent")
def category_recent(
    request: Request,
    category_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """分類頁點「N 筆紀錄」跳出的小視窗：最近的日期，點了開那一筆。"""
    cat = category_svc.get(db, user.id, category_id)
    ids = [cat.id] + [c.id for c in category_svc.list_categories(db, user.id) if c.parent_id == cat.id]
    txs = category_svc.recent_transactions(db, user.id, ids)
    return templates.TemplateResponse(request, "partials/category_recent.html", {"txs": txs})


# ---------------------------------------------------------------- 新增


@router.get("/new")
def new_category(
    request: Request,
    kind: str | None = None,
    parent: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    kind = _kind(kind)
    parent_cat = category_svc.get(db, user.id, int(parent)) if parent else None
    return _sheet(
        request,
        "partials/category_sheet.html",
        {"user": user, "cat": None, "kind": kind, "parent": parent_cat, "name": "", "icon": ""},
    )


@router.post("")
def create_category(
    request: Request,
    kind: str = Form(...),
    name: str = Form(""),
    icon: str = Form(""),
    parent_id: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    kind = _kind(kind)
    parent = opt_int(parent_id)
    try:
        category_svc.create(db, user.id, kind, name, parent, icon)
    except ServiceError as exc:
        db.rollback()
        parent_cat = category_svc.get(db, user.id, parent) if parent else None
        return _sheet(
            request,
            "partials/category_sheet.html",
            {"user": user, "cat": None, "kind": kind, "parent": parent_cat, "name": name,
             "icon": icon, "error": str(exc)},
        )
    return done(request, _list_url(kind))


@router.post("/reset")
def reset_categories(
    request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    category_svc.reset_to_defaults(db, user.id)
    return done(request, "/categories")


# ---------------------------------------------------------------- 編輯


@router.get("/{category_id}/edit")
def edit_category(
    request: Request, category_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    cat = category_svc.get(db, user.id, category_id)
    return _sheet(
        request,
        "partials/category_sheet.html",
        {"user": user, "cat": cat, "kind": cat.kind, "parent": cat.parent, "name": cat.name,
         "icon": cat.icon, "usage": category_svc.usage_counts(db, user.id).get(cat.id, 0)},
    )


@router.post("/{category_id}")
def update_category(
    request: Request,
    category_id: int,
    name: str = Form(""),
    icon: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    cat = category_svc.get(db, user.id, category_id)
    try:
        category_svc.update(db, user.id, category_id, name, icon)
    except ServiceError as exc:
        db.rollback()
        return _sheet(
            request,
            "partials/category_sheet.html",
            {"user": user, "cat": cat, "kind": cat.kind, "parent": cat.parent, "name": name,
             "icon": icon, "error": str(exc)},
        )
    return done(request, _list_url(cat.kind))


@router.post("/{category_id}/toggle")
def toggle_category(
    request: Request, category_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    cat = category_svc.get(db, user.id, category_id)
    category_svc.set_active(db, user.id, category_id, not cat.is_active)
    return done(request, _list_url(cat.kind))


@router.post("/{category_id}/move")
def move_category(
    request: Request,
    category_id: int,
    direction: int = Form(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    cat = category_svc.get(db, user.id, category_id)
    category_svc.move_order(db, user.id, category_id, -1 if direction < 0 else 1)
    return done(request, _list_url(cat.kind))


# ---------------------------------------------------------------- 刪除


def _delete_ctx(db: Session, user: User, cat, error=None) -> dict:
    children = category_svc.children_of(db, user.id, cat.id)
    usage = category_svc.usage_counts(db, user.id)
    used = usage.get(cat.id, 0) + sum(usage.get(c.id, 0) for c in children)
    doomed = {cat.id} | {c.id for c in children}
    targets = [
        c for c in category_svc.list_categories(db, user.id, cat.kind, active_only=True)
        if c.id not in doomed
    ]
    return {"user": user, "cat": cat, "children": children, "used": used, "targets": targets, "error": error}


@router.get("/{category_id}/delete")
def delete_category_confirm(
    request: Request, category_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    cat = category_svc.get(db, user.id, category_id)
    return _sheet(request, "partials/category_delete.html", _delete_ctx(db, user, cat))


@router.post("/{category_id}/delete")
def delete_category(
    request: Request,
    category_id: int,
    move_to: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    cat = category_svc.get(db, user.id, category_id)
    kind = cat.kind
    try:
        category_svc.delete(db, user.id, category_id, opt_int(move_to))
    except ServiceError as exc:
        db.rollback()
        return _sheet(request, "partials/category_delete.html", _delete_ctx(db, user, cat, str(exc)))
    return done(request, _list_url(kind))
