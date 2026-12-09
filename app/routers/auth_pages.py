from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import auth
from app.db import get_db
from app.services import users as user_svc
from app.web import templates

router = APIRouter()


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None, "username": ""})


@router.post("/login")
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    key = username.strip().lower()
    if auth.is_locked(key):
        error = "登入失敗次數過多，請 15 分鐘後再試"
    else:
        user = user_svc.authenticate(db, username, password)
        if user:
            auth.clear_failures(key)
            request.session.clear()
            request.session["user_id"] = user.id
            return RedirectResponse("/admin/" if user.is_admin else "/transactions", status_code=303)
        auth.record_failure(key)
        error = "帳號或密碼錯誤"
    return templates.TemplateResponse(
        request, "login.html", {"error": error, "username": username}, status_code=400
    )


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
