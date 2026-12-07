"""首頁儀表板。"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import dashboard as svc
from app.services.stocks import fmt_int, fmt_pct
from app.web import templates

router = APIRouter()


@router.get("/dashboard")
def dashboard_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "dashboard.html", {
        "user": user, "d": svc.build(db, user.id), "fmt_int": fmt_int, "fmt_pct": fmt_pct,
    })
