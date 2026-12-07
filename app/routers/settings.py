from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import nav
from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import users as user_svc
from app.services.common import ServiceError
from app.web import templates

router = APIRouter(prefix="/settings")


def _page(request: Request, user: User, *, nav_error=None, pw_error=None, saved=None, status=200):
    chosen = {item.key for item in nav.items_for(user.nav_keys)}
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "user": user,
            "nav_tree": nav.tree(),
            "chosen": chosen,
            "max_nav": nav.MAX_NAV,
            "nav_error": nav_error,
            "pw_error": pw_error,
            "saved": saved,
        },
        status_code=status,
    )


@router.get("")
def settings_page(request: Request, saved: str | None = None, user: User = Depends(current_user)):
    messages = {"nav": "導覽列已更新", "password": "密碼已更新"}
    return _page(request, user, saved=messages.get(saved or ""))


@router.post("/nav")
def save_nav(
    request: Request,
    items: list[str] = Form(default=[]),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        user_svc.set_nav(db, user, items)
    except ServiceError as exc:
        db.rollback()
        return _page(request, user, nav_error=str(exc), status=400)
    return RedirectResponse("/settings?saved=nav", status_code=303)


@router.post("/password")
def change_password(
    request: Request,
    current: str = Form(""),
    new: str = Form(""),
    confirm: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        user_svc.change_password(db, user, current, new, confirm)
    except ServiceError as exc:
        db.rollback()
        return _page(request, user, pw_error=str(exc), status=400)
    return RedirectResponse("/settings?saved=password", status_code=303)
