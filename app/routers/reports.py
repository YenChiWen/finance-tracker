import datetime as dt

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import User
from app.services import overview as overview_svc
from app.services import accounts as account_svc
from app.services import reports as report_svc
from app.services import stocks as stock_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from app.services.transactions import month_range
from app.web import done, is_htmx, opt_date, parse_month, shift_month, templates

router = APIRouter(prefix="/reports")


@router.get("/monthly")
def monthly_page(
    request: Request,
    month: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    year, mon = parse_month(month)
    py, pm = shift_month(year, mon, -1)
    ny, nm = shift_month(year, mon, 1)
    report = report_svc.monthly(db, user.id, year, mon)
    return templates.TemplateResponse(
        request,
        "report_monthly.html",
        {
            "user": user,
            "report": report,
            "cf": report_svc.activities(db, user.id, *month_range(year, mon), report.net),
            "month_str": f"{year:04d}-{mon:02d}",
            "prev_month": f"{py:04d}-{pm:02d}",
            "next_month": f"{ny:04d}-{nm:02d}",
        },
    )


@router.get("/yearly")
def yearly_page(
    request: Request,
    year: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    year = year or dt.date.today().year
    report = report_svc.yearly(db, user.id, year)
    return templates.TemplateResponse(
        request,
        "report_yearly.html",
        {"user": user, "report": report, "act": report_svc.year_activities(db, user.id, report)},
    )


@router.get("/balance")
def balance_page(
    request: Request,
    year: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    year = year or dt.date.today().year
    return templates.TemplateResponse(
        request,
        "report_balance.html",
        {"user": user, "report": report_svc.balance_sheet(db, user.id, year)},
    )


# ---------------------------------------------------------------- 資產負債表：手動調整月底金額


def _account_sheet(request, db, user, account_id: int, date: dt.date, value=None, note="", error=None):
    acc = account_svc.get(db, user.id, account_id)
    balance = account_svc.balances(db, user.id, date).get(acc.id, 0)
    is_card = acc.type == "credit_card"
    shown = -balance if is_card else balance
    entry = tx_svc.reconcile_entry(db, user.id, acc.id, date)
    return templates.TemplateResponse(
        request, "partials/balance_adjust_sheet.html",
        {"user": user, "acc": acc, "date": date, "shown": shown, "is_card": is_card, "entry": entry,
         "value": shown if value is None else value, "note": note, "error": error},
        # htmx 預設忽略 4xx 回應，所以驗證錯誤時也回 200 讓表單能顯示錯誤訊息
        status_code=200 if (not error or is_htmx(request)) else 400,
    )


def _price_sheet(request, db, user, date: dt.date, error=None, values=None):
    holdings = stock_svc.holdings_at(db, user.id, date)
    return templates.TemplateResponse(
        request, "partials/balance_prices_sheet.html",
        {"user": user, "date": date, "holdings": holdings, "fmt_price": stock_svc.fmt_price,
         "values": values or {}, "error": error},
        status_code=200 if (not error or is_htmx(request)) else 400,
    )


@router.get("/balance/edit")
def balance_edit(
    request: Request, date: str, account_id: int | None = None, stocks: int = 0,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    day = opt_date(date)
    if stocks:
        return _price_sheet(request, db, user, day)
    return _account_sheet(request, db, user, account_id, day)


@router.post("/balance/reconcile")
def balance_reconcile(
    request: Request, account_id: int = Form(...), date: str = Form(""), value: str = Form(""),
    note: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db),
):
    day = opt_date(date)
    try:
        tx_svc.reconcile(db, user.id, account_id, day, value, note)
    except ServiceError as exc:
        db.rollback()
        return _account_sheet(request, db, user, account_id, day, value, note, str(exc))
    return done(request, f"/reports/balance?year={day.year}")


@router.post("/balance/prices")
async def balance_prices(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    day = opt_date(str(form.get("date", "")))
    values = {k[6:]: str(v).strip() for k, v in form.items() if k.startswith("price_")}
    current = {h.symbol: h for h in stock_svc.holdings_at(db, user.id, day)}
    pending: list[tuple[str, str]] = []
    try:
        for symbol, text in values.items():
            h = current.get(symbol)
            if not text or h is None:
                continue
            new = stock_svc.parse_price(text)
            if h.price is not None and new == h.price:
                continue  # 沒改的不另外存一筆
            pending.append((symbol, text))
        for symbol, text in pending:
            stock_svc.set_price(db, user.id, symbol, day, text, commit=False)
        if pending:
            db.commit()
    except ServiceError as exc:
        db.rollback()
        return _price_sheet(request, db, user, day, f"{symbol}：{exc}", values)
    return done(request, f"/reports/balance?year={day.year}")


@router.get("/overview")
def overview_page(
    request: Request,
    months: int = 12,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    months = months if months in (12, 36, 60) else 12
    today = dt.date.today()
    return templates.TemplateResponse(
        request,
        "report_overview.html",
        {"user": user, "ov": overview_svc.build(db, user.id, months, today), "year": today.year, "month": None},
    )


@router.get("/export.xlsx")
def export_year(year: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import export

    year = year or dt.date.today().year
    return Response(
        export.year_workbook(db, user.id, year),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(export.filename(year))}"},
    )
