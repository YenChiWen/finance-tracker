from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import market

router = APIRouter(prefix="/market")


@router.post("/update")
def update_now(request: Request, back: str = Form("/stocks"), user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    """立即下載持有中股票的收盤價、外幣匯率（只下載公開行情）。"""
    request.session["market_msg"] = market.update_user(db, user.id).message
    return RedirectResponse(back if back in ("/stocks", "/fx") else "/stocks", status_code=303)
