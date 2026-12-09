"""外匯頁：持有量、平均成本、現值，以及換匯紀錄。"""

import datetime as dt
from decimal import Decimal
from itertools import groupby

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import FX_FORM_LABELS, FxForm, FxKind, User
from app.services import accounts as account_svc
from app.services import fx as fx_svc
from app.services.common import ServiceError
from app.web import done, is_htmx, opt_date, parse_month, shift_month, templates

router = APIRouter(prefix="/fx")


def _choices(db: Session, user: User, trade=None) -> dict:
    return {
        "currencies": fx_svc.CURRENCIES,
        "forms": FX_FORM_LABELS,
        "banks": fx_svc.funding_accounts(db, user.id, trade.account_id if trade else None),
    }


def _sheet(request: Request, db: Session, user: User, *, form: dict, trade=None, error=None, blocked=False):
    ctx = _choices(db, user, trade)
    ctx.update({"user": user, "form": form, "trade": trade, "error": error, "blocked": blocked})
    template = "partials/fx_sheet.html"
    if not is_htmx(request):
        template = "fx_page.html"
    return templates.TemplateResponse(request, template, ctx)


def _form_from(trade=None) -> dict:
    if trade is None:
        return {
            "kind": FxKind.EXCHANGE.value, "date": dt.date.today().isoformat(), "form": FxForm.SPOT.value,
            "from_currency": fx_svc.TWD, "from_amount": "", "to_currency": "USD", "to_amount": "",
            "rate": "", "account_id": None, "note": "",
        }
    return {
        "kind": trade.kind, "date": trade.date.isoformat(), "form": trade.form,
        "from_currency": trade.from_currency or fx_svc.TWD,
        "from_amount": _plain(fx_svc.from_cents(trade.from_amount)) if trade.from_amount else "",
        "to_currency": trade.to_currency, "to_amount": _plain(fx_svc.from_cents(trade.to_amount)),
        "rate": trade.rate, "account_id": trade.account_id, "note": trade.note,
    }


def _plain(amount) -> str:
    text = f"{amount:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


# ---------------------------------------------------------------- 頁面


@router.get("")
def fx_page(
    request: Request,
    month: str | None = None,
    view: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    year, mon = parse_month(month)
    # 頁籤：""＝全部；"a<帳戶id>"＝只看某個銀行帳戶的外幣
    fx_accounts = fx_svc.fx_accounts(db, user.id)
    account = next((a for a in fx_accounts if view == f"a{a.id}"), None)
    view = f"a{account.id}" if account else ""
    acc_id = account.id if account else None
    ov = fx_svc.overview(db, user.id, account_id=acc_id)
    year_stats = fx_svc.year_stats(db, user.id, year, account_id=acc_id)
    stat = year_stats[mon - 1]
    prev = year_stats[mon - 2] if mon > 1 else fx_svc.month_stat(db, user.id, year - 1, 12, account_id=acc_id)
    trades = list(reversed(fx_svc.trades_in_month(db, user.id, year, mon, account_id=acc_id)))
    by_date = [(d, list(items)) for d, items in groupby(trades, key=lambda t: t.date)]
    py, pm = shift_month(year, mon, -1)
    ny, nm = shift_month(year, mon, 1)
    active_months = [s for s in year_stats if s.count or s.end_value]
    return templates.TemplateResponse(
        request,
        "fx.html",
        {
            "user": user,
            "fx_accounts": fx_accounts,
            "account": account,
            "view": view,
            "vq": f"&view={view}" if view else "",
            "ov": ov,
            "stat": stat,
            "prev_value": prev.end_value,
            "year_stats": year_stats,
            "year_totals": {
                "twd_in": sum(s.twd_in for s in year_stats),
                "twd_out": sum(s.twd_out for s in year_stats),
                "interest_twd": sum(s.interest_twd for s in year_stats),
                "realized": sum((s.realized for s in year_stats), Decimal(0)),
                "count": sum(s.count for s in year_stats),
            },
            "has_year_data": bool(active_months),
            "year": year,
            "month": mon,
            "month_str": f"{year:04d}-{mon:02d}",
            "prev_month": f"{py:04d}-{pm:02d}",
            "next_month": f"{ny:04d}-{nm:02d}",
            "by_date": by_date,
            "has_banks": bool(_choices(db, user)["banks"]),
            "forms": FX_FORM_LABELS,
            "names": fx_svc.CURRENCY_NAMES,
            "fmt": fx_svc.fmt,
            "fmt_rate": fx_svc.fmt_rate,
            "fmt_twd": fx_svc.fmt_twd,
            "fmt_avg": fx_svc.fmt_avg,
            "cents": fx_svc.from_cents,
        },
    )


def _default_account(db: Session, user: User) -> int | None:
    """預設帳戶：上一筆換匯用的帳戶；沒有的話優先選銀行帳戶。"""
    choices = fx_svc.funding_accounts(db, user.id)
    ids = {a.id for a in choices}
    for t in reversed(fx_svc.list_trades(db, user.id, with_stocks=False)):
        if t.account_id in ids:
            return t.account_id
    pool = [a for a in choices if a.type == "bank"] or choices
    return pool[0].id if pool else None


@router.get("/new")
def new_trade(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = _form_from()
    form["account_id"] = _default_account(db, user)
    return _sheet(request, db, user, form=form)


def _raw(kind, date, form, from_currency, from_amount, to_currency, to_amount, rate, account_id, note) -> dict:
    return {
        "kind": kind or FxKind.EXCHANGE.value, "date": date, "form": form or FxForm.SPOT.value,
        "from_currency": from_currency, "from_amount": from_amount, "to_currency": to_currency,
        "to_amount": to_amount, "rate": rate,
        "account_id": int(account_id) if account_id and account_id.isdigit() else None, "note": note,
    }


def _kwargs(raw: dict) -> dict:
    out = dict(raw)
    out["date"] = opt_date(raw["date"])
    return out


@router.post("")
def create_trade(
    request: Request,
    kind: str = Form(""), date: str = Form(""), form: str = Form(""),
    from_currency: str = Form(""), from_amount: str = Form(""),
    to_currency: str = Form(""), to_amount: str = Form(""),
    rate: str = Form(""), account_id: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = _raw(kind, date, form, from_currency, from_amount, to_currency, to_amount, rate, account_id, note)
    try:
        fx_svc.create(db, user.id, **_kwargs(raw))
    except ServiceError as exc:
        return _sheet(request, db, user, form=raw, error=str(exc))
    return done(request, "/fx")


# ---------------------------------------------------------------- 更新匯率


@router.get("/rate")
def rate_sheet(
    request: Request, currency: str, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    found = fx_svc.latest_rate(db, user.id, currency)
    return templates.TemplateResponse(
        request,
        "partials/fx_rate_sheet.html",
        {
            "user": user, "currency": currency, "name": fx_svc.CURRENCY_NAMES.get(currency, currency),
            "current": fx_svc.fmt_rate(found[0]) if found else "", "today": dt.date.today(), "error": None,
        },
    )


@router.post("/rate")
def save_rate(
    request: Request,
    currency: str = Form(""), date: str = Form(""), rate: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    try:
        fx_svc.set_rate(db, user.id, currency, opt_date(date), rate)
    except ServiceError as exc:
        db.rollback()
        return templates.TemplateResponse(
            request,
            "partials/fx_rate_sheet.html",
            {
                "user": user, "currency": currency, "name": fx_svc.CURRENCY_NAMES.get(currency, currency),
                "current": rate, "today": dt.date.today(), "error": str(exc),
            },
        )
    return done(request, "/fx")


@router.get("/{trade_id}/edit")
def edit_trade(request: Request, trade_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    trade = fx_svc.get(db, user.id, trade_id)
    return _sheet(request, db, user, form=_form_from(trade), trade=trade)


@router.post("/{trade_id}")
def update_trade(
    request: Request, trade_id: int,
    kind: str = Form(""), date: str = Form(""), form: str = Form(""),
    from_currency: str = Form(""), from_amount: str = Form(""),
    to_currency: str = Form(""), to_amount: str = Form(""),
    rate: str = Form(""), account_id: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    trade = fx_svc.get(db, user.id, trade_id)
    raw = _raw(kind, date, form, from_currency, from_amount, to_currency, to_amount, rate, account_id, note)
    try:
        fx_svc.update(db, user.id, trade_id, **_kwargs(raw))
    except ServiceError as exc:
        trade = fx_svc.get(db, user.id, trade_id)
        return _sheet(request, db, user, form=raw, trade=trade, error=str(exc))
    return done(request, "/fx")


@router.post("/{trade_id}/delete")
def delete_trade(request: Request, trade_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    trade = fx_svc.get(db, user.id, trade_id)
    try:
        fx_svc.delete(db, user.id, trade_id)
    except ServiceError as exc:
        trade = fx_svc.get(db, user.id, trade_id)
        return _sheet(request, db, user, form=_form_from(trade), trade=trade, error=str(exc), blocked=True)
    return done(request, "/fx")
