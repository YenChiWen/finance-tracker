"""貸款頁：房貸、信貸、個人借貸。"""

import datetime as dt

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import LOAN_KIND_ICONS, LOAN_KIND_LABELS, LOAN_METHOD_LABELS, User
from app.services import loans as loan_svc
from app.services import properties as prop_svc
from app.services.common import ServiceError
from app.services.stocks import fmt_int
from app.web import done, is_htmx, opt_date, templates

router = APIRouter(prefix="/loans")

CTX = {"fmt_int": fmt_int, "kind_labels": LOAN_KIND_LABELS, "kind_icons": LOAN_KIND_ICONS,
       "method_labels": LOAN_METHOD_LABELS}

FIELDS = ("kind", "direction", "name", "counterparty", "date", "principal", "paid_before", "rate",
          "term_months", "grace_months", "method", "pay_day", "account_id", "pay_account_id",
          "property_id", "note")


def _render(request: Request, template: str, ctx: dict, title: str):
    if is_htmx(request):
        return templates.TemplateResponse(request, template, ctx)
    return templates.TemplateResponse(request, "sheet_page.html", {**ctx, "sheet_template": template, "page_title": title})


def _form_from(loan=None, kind="credit", direction="borrow") -> dict:
    if loan is None:
        return {"kind": kind, "direction": direction, "name": "", "counterparty": "",
                "date": dt.date.today().isoformat(), "principal": "", "paid_before": "", "rate": "",
                "term_months": "", "grace_months": "", "method": "free" if kind == "personal" else "annuity",
                "pay_day": "", "account_id": "", "pay_account_id": "", "property_id": "", "note": "",
                "existing": ""}
    f = {k: getattr(loan, k) for k in FIELDS}
    f["date"] = loan.date.isoformat()
    f = {k: ("" if v is None else v) for k, v in f.items()}
    f["existing"] = "1" if loan.account_id is None else ""
    return f


def _loan_sheet(request, db, user, form, loan=None, error=None):
    keep = [int(x) for x in (form.get("account_id"), form.get("pay_account_id")) if str(x or "").isdigit()]
    ctx = {"user": user, "form": form, "loan": loan, "error": error,
           "accounts": loan_svc.money_accounts(db, user.id, *keep),
           "properties": [s.prop for s in prop_svc.states(db, user.id) if not s.is_sold or
                          (loan and loan.property_id == s.prop.id)], **CTX}
    return _render(request, "partials/loan_sheet.html", ctx, "貸款")


def _fields(raw: dict) -> dict:
    out = {k: raw.get(k, "") for k in FIELDS}
    out["date"] = opt_date(raw.get("date"))
    if raw.get("existing"):
        out["account_id"] = ""  # 開始記帳前就有的貸款：不影響帳戶餘額
    return out


# ---------------------------------------------------------------- 頁面


@router.get("")
def loans_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "loans.html", {"user": user, "ov": loan_svc.overview(db, user.id), **CTX})


@router.get("/new")
def new_loan(request: Request, kind: str = "credit", direction: str = "borrow", property_id: str = "",
             user: User = Depends(current_user), db: Session = Depends(get_db)):
    kind = kind if kind in LOAN_KIND_LABELS else "credit"
    form = _form_from(kind=kind, direction="lend" if direction == "lend" else "borrow")
    if property_id.isdigit():
        form["property_id"] = int(property_id)
        form["kind"] = "mortgage"
    return _loan_sheet(request, db, user, form)


def _raw_form(**kw) -> dict:
    return kw


@router.post("")
def create_loan(
    request: Request,
    kind: str = Form(""), direction: str = Form("borrow"), name: str = Form(""), counterparty: str = Form(""),
    date: str = Form(""), principal: str = Form(""), paid_before: str = Form(""), rate: str = Form(""),
    term_months: str = Form(""), grace_months: str = Form(""), method: str = Form(""), pay_day: str = Form(""),
    account_id: str = Form(""), pay_account_id: str = Form(""), property_id: str = Form(""), note: str = Form(""),
    existing: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = dict(kind=kind, direction=direction, name=name, counterparty=counterparty, date=date,
               principal=principal, paid_before=paid_before, rate=rate, term_months=term_months,
               grace_months=grace_months, method=method, pay_day=pay_day, account_id=account_id,
               pay_account_id=pay_account_id, property_id=property_id, note=note, existing=existing)
    try:
        loan = loan_svc.create(db, user.id, **_fields(raw))
    except ServiceError as exc:
        return _loan_sheet(request, db, user, _intify(raw), error=str(exc))
    return done(request, f"/loans/{loan.id}")


def _intify(raw: dict) -> dict:
    out = dict(raw)
    for k in ("account_id", "pay_account_id", "property_id"):
        out[k] = int(out[k]) if str(out.get(k) or "").isdigit() else ""
    return out


@router.get("/{loan_id}")
def loan_detail(request: Request, loan_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loan = loan_svc.get(db, user.id, loan_id)
    st = loan_svc.state_of(loan)
    schedule = st.schedule()
    return templates.TemplateResponse(request, "loan_detail.html", {
        "user": user, "loan": loan, "st": st, "schedule": schedule,
        "payments": list(reversed(loan.payments)), **CTX,
    })


@router.get("/{loan_id}/edit")
def edit_loan(request: Request, loan_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loan = loan_svc.get(db, user.id, loan_id)
    return _loan_sheet(request, db, user, _form_from(loan), loan)


@router.post("/{loan_id}")
def update_loan(
    request: Request, loan_id: int,
    kind: str = Form(""), direction: str = Form("borrow"), name: str = Form(""), counterparty: str = Form(""),
    date: str = Form(""), principal: str = Form(""), paid_before: str = Form(""), rate: str = Form(""),
    term_months: str = Form(""), grace_months: str = Form(""), method: str = Form(""), pay_day: str = Form(""),
    account_id: str = Form(""), pay_account_id: str = Form(""), property_id: str = Form(""), note: str = Form(""),
    existing: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = dict(kind=kind, direction=direction, name=name, counterparty=counterparty, date=date,
               principal=principal, paid_before=paid_before, rate=rate, term_months=term_months,
               grace_months=grace_months, method=method, pay_day=pay_day, account_id=account_id,
               pay_account_id=pay_account_id, property_id=property_id, note=note, existing=existing)
    try:
        loan_svc.update(db, user.id, loan_id, **_fields(raw))
    except ServiceError as exc:
        return _loan_sheet(request, db, user, _intify(raw), loan_svc.get(db, user.id, loan_id), str(exc))
    return done(request, f"/loans/{loan_id}")


@router.post("/{loan_id}/delete")
def delete_loan(request: Request, loan_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loan_svc.delete(db, user.id, loan_id)
    return done(request, "/loans")


# ---------------------------------------------------------------- 繳款


def _payment_sheet(request, db, user, loan, form, error=None):
    st = loan_svc.state_of(loan)
    keep = [int(form["account_id"])] if str(form.get("account_id") or "").isdigit() else []
    ctx = {"user": user, "loan": loan, "st": st, "form": form, "error": error,
           "accounts": loan_svc.money_accounts(db, user.id, *keep), **CTX}
    return _render(request, "partials/loan_payment_sheet.html", ctx, "繳款")


@router.get("/{loan_id}/pay")
def new_payment(request: Request, loan_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loan = loan_svc.get(db, user.id, loan_id)
    st = loan_svc.state_of(loan)
    principal, interest = st.next_split()
    last_acc = loan.payments[-1].account_id if loan.payments else None
    form = {"date": (st.next_due if st.next_due and st.next_due <= dt.date.today() else dt.date.today()).isoformat(),
            "principal": "" if principal is None else principal, "interest": interest or "", "fee": "",
            "account_id": last_acc or loan.pay_account_id or loan.account_id or "", "note": ""}
    return _payment_sheet(request, db, user, loan, form)


@router.post("/{loan_id}/pay")
def add_payment(
    request: Request, loan_id: int,
    date: str = Form(""), principal: str = Form(""), interest: str = Form(""), fee: str = Form(""),
    account_id: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    loan = loan_svc.get(db, user.id, loan_id)
    form = {"date": date, "principal": principal, "interest": interest, "fee": fee,
            "account_id": int(account_id) if account_id.isdigit() else "", "note": note}
    try:
        loan_svc.add_payment(db, user.id, loan_id, date=opt_date(date), principal=principal, interest=interest,
                             fee=fee, account_id=account_id or None, note=note)
    except ServiceError as exc:
        return _payment_sheet(request, db, user, loan_svc.get(db, user.id, loan_id), form, str(exc))
    return done(request, f"/loans/{loan_id}")


@router.post("/payments/{payment_id}/delete")
def delete_payment(request: Request, payment_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loan = loan_svc.delete_payment(db, user.id, payment_id)
    return done(request, f"/loans/{loan.id}")
