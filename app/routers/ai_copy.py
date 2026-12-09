"""「複製給 AI」：預覽去除個資的財務摘要，一鍵複製，貼到 AI 網頁版去問。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import ai_export
from app.web import is_htmx, templates

router = APIRouter(prefix="/ai")

TITLES = {"stocks": "股票持股", "balance": "資產負債"}


@router.get("/copy")
def copy_sheet(request: Request, what: str = "stocks", user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    if what not in TITLES:
        raise HTTPException(404)
    ctx = {
        "user": user, "what": what, "title": TITLES[what], "data": ai_export.build(db, user.id, what),
        "questions": ai_export.QUESTIONS[what], "instructions": ai_export.INSTRUCTIONS,
    }
    template = "partials/ai_copy_sheet.html" if is_htmx(request) else "ai_copy_page.html"
    return templates.TemplateResponse(request, template, ctx)
