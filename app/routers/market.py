from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import market

router = APIRouter(prefix="/market")


def _safe_back(back: str) -> str:
    """只允許回到股票或外匯頁（可保留 ?view=... 等查詢參數）。"""
    if "\r" in back or "\n" in back:
        return "/stocks"
    if back in ("/stocks", "/fx") or back.startswith(("/stocks?", "/fx?")):
        return back
    return "/stocks"


@router.post("/update")
def update_now(request: Request, back: str = Form("/stocks"), user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    """立即下載持有中股票的收盤價、外幣匯率（只下載公開行情）。"""
    request.session["market_msg"] = market.update_user(db, user.id).message
    return RedirectResponse(_safe_back(back), status_code=303)
