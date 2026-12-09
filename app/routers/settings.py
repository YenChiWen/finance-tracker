import json

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import nav
from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import portability
from app.services import users as user_svc
from app.services.common import ServiceError
from app.web import templates

router = APIRouter(prefix="/settings")


def _page(request: Request, user: User, *, nav_error=None, pw_error=None, io_error=None, saved=None, status=200):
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
            "io_error": io_error,
            "versions": portability.list_versions(user.id),
            "saved": saved,
        },
        status_code=status,
    )


@router.get("")
def settings_page(request: Request, saved: str | None = None, user: User = Depends(current_user)):
    messages = {
        "nav": "導覽列已更新",
        "password": "密碼已更新",
        "import": "已匯入並開始使用，原本的資料存在「資料版本」",
        "switch": "已切換版本",
        "rename": "標籤已更新",
        "delete": "版本已刪除",
    }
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


@router.get("/export")
def export_data(user: User = Depends(current_user), db: Session = Depends(get_db)):
    data = portability.export_user(db, user.id)
    return Response(
        json.dumps(data, ensure_ascii=False, indent=1),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{portability.export_filename(user)}"'},
    )


@router.post("/import")
async def import_data(
    request: Request,
    file: UploadFile = File(...),
    label: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        data = portability.parse(await file.read())
        name = label.strip() or (file.filename or "").rsplit(".", 1)[0] or "匯入的資料"
        portability.import_user(db, user.id, data, name)
    except ServiceError as exc:
        return _page(request, user, io_error=str(exc), status=400)
    return RedirectResponse("/settings?saved=import", status_code=303)


def _version_action(request: Request, user: User, action, saved: str):
    try:
        action()
    except ServiceError as exc:
        return _page(request, user, io_error=str(exc), status=400)
    return RedirectResponse(f"/settings?saved={saved}", status_code=303)


@router.post("/versions/{vid}/switch")
def switch_version(request: Request, vid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _version_action(request, user, lambda: portability.switch_version(db, user.id, vid), "switch")


@router.post("/versions/{vid}/rename")
def rename_version(request: Request, vid: str, label: str = Form(""), user: User = Depends(current_user)):
    return _version_action(request, user, lambda: portability.rename_version(user.id, vid, label), "rename")


@router.post("/versions/{vid}/delete")
def delete_version(request: Request, vid: str, user: User = Depends(current_user)):
    return _version_action(request, user, lambda: portability.delete_version(user.id, vid), "delete")
