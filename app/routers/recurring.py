import datetime as dt

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import CategoryKind, TxType, User
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import recurring as svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from app.web import opt_date, opt_int, templates

router = APIRouter(prefix="/recurring")


def _page(request, db, user, form, rule=None, error=None, status=200):
    return templates.TemplateResponse(request, "recurring_form.html", {
        "user": user, "form": form, "rule": rule, "error": error,
        "accounts": account_svc.list_accounts(db, user.id, active_only=True),
        "expense_cats": category_svc.list_categories(db, user.id, CategoryKind.EXPENSE, active_only=True),
        "income_cats": category_svc.list_categories(db, user.id, CategoryKind.INCOME, active_only=True),
    }, status_code=status)


def _fields(f: dict) -> dict:
    return {
        "name": f["name"], "type_": f["type"], "amount": f["amount"], "account_id": opt_int(f["account_id"]),
        "to_account_id": opt_int(f["to_account_id"]),
        "category_id": opt_int(f["expense_category_id"] if f["type"] == TxType.EXPENSE else f["income_category_id"]),
        "day": f["day"], "start_date": opt_date(f["start_date"]), "end_date": opt_date(f["end_date"]),
        "auto": bool(f["auto"]), "note": f["note"],
    }


def _blank(today: dt.date) -> dict:
    return {"name": "", "type": TxType.EXPENSE.value, "amount": "", "account_id": "", "to_account_id": "",
            "expense_category_id": "", "income_category_id": "", "day": str(today.day),
            "start_date": today.isoformat(), "end_date": "", "auto": False, "note": ""}


def _from_rule(r) -> dict:
    return {"name": r.name, "type": r.type, "amount": str(r.amount), "account_id": str(r.account_id),
            "to_account_id": str(r.to_account_id or ""),
            "expense_category_id": str(r.category_id or "") if r.type == TxType.EXPENSE else "",
            "income_category_id": str(r.category_id or "") if r.type == TxType.INCOME else "",
            "day": str(r.day), "start_date": r.next_date.isoformat(), "end_date": r.end_date.isoformat() if r.end_date else "",
            "auto": r.auto, "note": r.note}


@router.get("")
def list_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "recurring.html", {
        "user": user, "rules": svc.list_rules(db, user.id), "today": dt.date.today(),
    })


@router.get("/new")
def new_page(request: Request, from_tx: int | None = None, user: User = Depends(current_user),
             db: Session = Depends(get_db)):
    form = _blank(dt.date.today())
    if from_tx:  # 從某一筆明細建立：帶入金額、帳戶、分類，下個月同一天開始
        tx = tx_svc.get(db, user.id, from_tx)
        nxt = svc.following(tx.date, tx.date.day)
        form.update({
            "name": tx.note or (tx.category.name if tx.category else "每月轉帳"), "type": tx.type,
            "amount": str(tx.amount), "account_id": str(tx.account_id), "to_account_id": str(tx.to_account_id or ""),
            "expense_category_id": str(tx.category_id or "") if tx.type == TxType.EXPENSE else "",
            "income_category_id": str(tx.category_id or "") if tx.type == TxType.INCOME else "",
            "day": str(tx.date.day), "start_date": nxt.isoformat(),
        })
    return _page(request, db, user, form)


def _read_form(name, type, amount, account_id, to_account_id, expense_category_id, income_category_id,
               day, start_date, end_date, auto, note) -> dict:
    return {"name": name, "type": type or TxType.EXPENSE.value, "amount": amount, "account_id": account_id,
            "to_account_id": to_account_id, "expense_category_id": expense_category_id,
            "income_category_id": income_category_id, "day": day, "start_date": start_date,
            "end_date": end_date, "auto": bool(auto), "note": note}


@router.post("/new")
def create(request: Request, name: str = Form(""), type: str = Form(""), amount: str = Form(""),
           account_id: str = Form(""), to_account_id: str = Form(""), expense_category_id: str = Form(""),
           income_category_id: str = Form(""), day: str = Form(""), start_date: str = Form(""),
           end_date: str = Form(""), auto: str = Form(""), note: str = Form(""),
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = _read_form(name, type, amount, account_id, to_account_id, expense_category_id, income_category_id,
                      day, start_date, end_date, auto, note)
    try:
        svc.create(db, user.id, **_fields(form))
    except ServiceError as exc:
        db.rollback()
        return _page(request, db, user, form, error=str(exc), status=400)
    return RedirectResponse("/recurring", status_code=303)


@router.get("/{rule_id}/edit")
def edit_page(request: Request, rule_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rule = svc.get(db, user.id, rule_id)
    return _page(request, db, user, _from_rule(rule), rule)


@router.post("/{rule_id}")
def update(request: Request, rule_id: int, name: str = Form(""), type: str = Form(""), amount: str = Form(""),
           account_id: str = Form(""), to_account_id: str = Form(""), expense_category_id: str = Form(""),
           income_category_id: str = Form(""), day: str = Form(""), start_date: str = Form(""),
           end_date: str = Form(""), auto: str = Form(""), note: str = Form(""),
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    rule = svc.get(db, user.id, rule_id)
    form = _read_form(name, type, amount, account_id, to_account_id, expense_category_id, income_category_id,
                      day, start_date, end_date, auto, note)
    try:
        svc.update(db, user.id, rule_id, **_fields(form))
    except ServiceError as exc:
        db.rollback()
        return _page(request, db, user, form, rule, error=str(exc), status=400)
    return RedirectResponse("/recurring", status_code=303)


@router.post("/{rule_id}/delete")
def delete(rule_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.delete(db, user.id, rule_id)
    return RedirectResponse("/recurring", status_code=303)


@router.post("/{rule_id}/toggle")
def toggle(rule_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.toggle(db, user.id, rule_id)
    return RedirectResponse("/recurring", status_code=303)


def _safe_back(back: str) -> str:
    """只允許站內路徑；擋掉 //、/\\（瀏覽器會當成外部網址）與換行字元。"""
    if not back.startswith("/") or back[1:2] in ("/", "\\") or any(c in back for c in "\r\n"):
        return "/transactions"
    return back


@router.post("/{rule_id}/confirm")
def confirm(rule_id: int, amount: str = Form(""), back: str = Form("/transactions"),
            expected_date: str = Form(""),
            user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.confirm(db, user.id, rule_id, amount or None, expected_date=opt_date(expected_date))
    return RedirectResponse(_safe_back(back), status_code=303)


@router.post("/{rule_id}/skip")
def skip(rule_id: int, back: str = Form("/transactions"), expected_date: str = Form(""),
         user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.skip(db, user.id, rule_id, expected_date=opt_date(expected_date))
    return RedirectResponse(_safe_back(back), status_code=303)
