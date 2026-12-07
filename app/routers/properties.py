"""不動產頁：購入、估價、出售，以及擔保的房貸。"""

import datetime as dt

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import PROPERTY_KINDS, User
from app.services import loans as loan_svc
from app.services import properties as prop_svc
from app.services.common import ServiceError
from app.services.stocks import fmt_int, fmt_pct
from app.web import done, is_htmx, opt_date, templates

router = APIRouter(prefix="/properties")

CTX = {"fmt_int": fmt_int, "fmt_pct": fmt_pct, "kinds": PROPERTY_KINDS}
FIELDS = ("name", "kind", "address", "date", "price", "costs", "pay_account_id", "note")


def _render(request: Request, template: str, ctx: dict, title: str):
    if is_htmx(request):
        return templates.TemplateResponse(request, template, ctx)
    return templates.TemplateResponse(request, "sheet_page.html", {**ctx, "sheet_template": template, "page_title": title})


def _accounts(db, user, *keep):
    return loan_svc.money_accounts(db, user.id, *[int(k) for k in keep if str(k or "").isdigit()])


def _sheet(request, db, user, form, prop=None, error=None):
    ctx = {"user": user, "form": form, "prop": prop, "error": error,
           "accounts": _accounts(db, user, form.get("pay_account_id")), **CTX}
    return _render(request, "partials/property_sheet.html", ctx, "不動產")


def _raw(name, kind, address, date, price, costs, pay_account_id, note, existing) -> dict:
    return {"name": name, "kind": kind, "address": address, "date": date, "price": price, "costs": costs,
            "pay_account_id": int(pay_account_id) if pay_account_id.isdigit() else "", "note": note,
            "existing": existing}


def _fields(raw: dict) -> dict:
    out = {k: raw[k] for k in FIELDS}
    out["date"] = opt_date(raw["date"])
    if raw.get("existing"):
        out["pay_account_id"] = ""
    return out


@router.get("")
def properties_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "properties.html",
                                      {"user": user, "ov": prop_svc.overview(db, user.id), **CTX})


@router.get("/new")
def new_property(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = {"name": "", "kind": "home", "address": "", "date": dt.date.today().isoformat(), "price": "",
            "costs": "", "pay_account_id": "", "note": "", "existing": ""}
    return _sheet(request, db, user, form)


@router.post("")
def create_property(
    request: Request, name: str = Form(""), kind: str = Form("home"), address: str = Form(""),
    date: str = Form(""), price: str = Form(""), costs: str = Form(""), pay_account_id: str = Form(""),
    note: str = Form(""), existing: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = _raw(name, kind, address, date, price, costs, pay_account_id, note, existing)
    try:
        prop = prop_svc.create(db, user.id, **_fields(raw))
    except ServiceError as exc:
        return _sheet(request, db, user, raw, error=str(exc))
    return done(request, f"/properties/{prop.id}")


@router.get("/{prop_id}")
def property_detail(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop = prop_svc.get(db, user.id, prop_id)
    st = prop_svc.state_of(db, prop)
    from sqlalchemy import select

    from app.models import Loan

    all_loans = [loan_svc.state_of(l) for l in db.scalars(select(Loan).where(Loan.property_id == prop.id)).unique()]
    return templates.TemplateResponse(request, "property_detail.html", {
        "user": user, "p": prop, "st": st, "loans": all_loans, "values": list(reversed(prop.values)), **CTX,
    })


@router.get("/{prop_id}/edit")
def edit_property(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = prop_svc.get(db, user.id, prop_id)
    form = {"name": p.name, "kind": p.kind, "address": p.address, "date": p.date.isoformat(), "price": p.price,
            "costs": p.costs or "", "pay_account_id": p.pay_account_id or "", "note": p.note,
            "existing": "" if p.pay_account_id else "1"}
    return _sheet(request, db, user, form, p)


@router.post("/{prop_id}")
def update_property(
    request: Request, prop_id: int, name: str = Form(""), kind: str = Form("home"), address: str = Form(""),
    date: str = Form(""), price: str = Form(""), costs: str = Form(""), pay_account_id: str = Form(""),
    note: str = Form(""), existing: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = _raw(name, kind, address, date, price, costs, pay_account_id, note, existing)
    try:
        prop_svc.update(db, user.id, prop_id, **_fields(raw))
    except ServiceError as exc:
        return _sheet(request, db, user, raw, prop_svc.get(db, user.id, prop_id), str(exc))
    return done(request, f"/properties/{prop_id}")


@router.post("/{prop_id}/delete")
def delete_property(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop_svc.delete(db, user.id, prop_id)
    return done(request, "/properties")


# ---------------------------------------------------------------- 估價、出售


def _value_sheet(request, db, user, prop, form, error=None):
    st = prop_svc.state_of(db, prop)
    return _render(request, "partials/property_value_sheet.html",
                   {"user": user, "p": prop, "st": st, "form": form, "error": error, **CTX}, "更新估價")


@router.get("/{prop_id}/value")
def value_form(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop = prop_svc.get(db, user.id, prop_id)
    return _value_sheet(request, db, user, prop, {"date": dt.date.today().isoformat(), "value": "", "note": ""})


@router.post("/{prop_id}/value")
def set_value(request: Request, prop_id: int, date: str = Form(""), value: str = Form(""), note: str = Form(""),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        prop_svc.set_value(db, user.id, prop_id, date=opt_date(date), value=value, note=note)
    except ServiceError as exc:
        prop = prop_svc.get(db, user.id, prop_id)
        return _value_sheet(request, db, user, prop, {"date": date, "value": value, "note": note}, str(exc))
    return done(request, f"/properties/{prop_id}")


@router.post("/values/{value_id}/delete")
def delete_value(request: Request, value_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop = prop_svc.delete_value(db, user.id, value_id)
    return done(request, f"/properties/{prop.id}")


def _sell_sheet(request, db, user, prop, form, error=None):
    st = prop_svc.state_of(db, prop)
    ctx = {"user": user, "p": prop, "st": st, "form": form, "error": error,
           "accounts": _accounts(db, user, form.get("account_id")), **CTX}
    return _render(request, "partials/property_sell_sheet.html", ctx, "出售")


@router.get("/{prop_id}/sell")
def sell_form(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop = prop_svc.get(db, user.id, prop_id)
    form = {"date": (prop.sold_date or dt.date.today()).isoformat(), "price": prop.sale_price or "",
            "costs": prop.sale_costs or "", "account_id": prop.sale_account_id or prop.pay_account_id or ""}
    return _sell_sheet(request, db, user, prop, form)


@router.post("/{prop_id}/sell")
def sell(request: Request, prop_id: int, date: str = Form(""), price: str = Form(""), costs: str = Form(""),
         account_id: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        prop_svc.sell(db, user.id, prop_id, date=opt_date(date), price=price, costs=costs, account_id=account_id or None)
    except ServiceError as exc:
        prop = prop_svc.get(db, user.id, prop_id)
        form = {"date": date, "price": price, "costs": costs, "account_id": int(account_id) if account_id.isdigit() else ""}
        return _sell_sheet(request, db, user, prop, form, str(exc))
    return done(request, f"/properties/{prop_id}")


@router.post("/{prop_id}/unsell")
def unsell(request: Request, prop_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prop_svc.unsell(db, user.id, prop_id)
    return done(request, f"/properties/{prop_id}")
