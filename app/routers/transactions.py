"""明細：兩種檢視方式

- 清單（list）：整個月依日期排列
- 月曆（calendar）：月曆上每天顯示收支，點某一天只看那天的紀錄
"""

import calendar
import datetime as dt
from urllib.parse import quote, urlsplit
from itertools import groupby

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import CategoryKind, TxType, User
from app.services import reports as report_svc
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from app.web import is_htmx, opt_date, opt_int, parse_month, shift_month, templates

router = APIRouter()

VIEWS = ("list", "calendar")


# ---------------------------------------------------------------- 檢視狀態


def _view_state(request: Request, month: str | None, view: str | None, day: str | None) -> tuple[int, int, str, dt.date]:
    """決定要看哪個月、哪種檢視、月曆上選哪一天。檢視方式會記住。"""
    picked = opt_date(day) if day else None
    if picked and not month:
        year, mon = picked.year, picked.month
    else:
        year, mon = parse_month(month)
    if view in VIEWS:
        request.session["tx_view"] = view
    view = request.session.get("tx_view", "list")

    start, end = tx_svc.month_range(year, mon)
    if not picked or not start <= picked <= end:
        today = dt.date.today()
        picked = today if start <= today <= end else start
    return year, mon, view, picked


def _month_ctx(
    db: Session, user: User, year: int, month: int, *,
    view: str = "list", day: dt.date | None = None, account_id=None, category_id=None, query: str = "",
) -> dict:
    """明細清單、月曆與月摘要需要的資料。query：關鍵字（備註、分類、帳戶名稱或金額）。"""
    start, end = tx_svc.month_range(year, month)
    txs = tx_svc.list_between(db, user.id, start, end, account_id, category_id)
    query = (query or "").strip()
    if query:
        txs = [t for t in txs if tx_svc.matches(t, query)]
    days = []
    for d, items in groupby(txs, key=lambda t: t.date):
        items = list(items)
        spent = sum(t.amount for t in items if t.type == TxType.EXPENSE)
        earned = sum(t.amount for t in items if t.type == TxType.INCOME)
        days.append((d, items, spent, earned))
    by_day = {d: (items, spent, earned) for d, items, spent, earned in days}

    day = day or start
    # 月曆：週日開始，每格是 (日期, 是否本月, 支出, 收入, 筆數)
    weeks = []
    for week in calendar.Calendar(firstweekday=6).monthdatescalendar(year, month):
        row = []
        for d in week:
            items, spent, earned = by_day.get(d, ([], 0, 0))
            row.append((d, d.month == month, spent, earned, len(items)))
        weeks.append(row)
    day_items, day_spent, day_earned = by_day.get(day, ([], 0, 0))

    py, pm = shift_month(year, month, -1)
    ny, nm = shift_month(year, month, 1)
    return {
        "year": year,
        "month": month,
        "month_str": f"{year:04d}-{month:02d}",
        "prev_month": f"{py:04d}-{pm:02d}",
        "next_month": f"{ny:04d}-{nm:02d}",
        "view": view,
        "day": day,
        "today": dt.date.today(),
        "days": days,
        "weeks": weeks,
        "day_items": day_items,
        "day_spent": day_spent,
        "day_earned": day_earned,
        "income_total": sum(t.amount for t in txs if t.type == TxType.INCOME),
        "expense_total": sum(t.amount for t in txs if t.type == TxType.EXPENSE),
        "filter_account_id": account_id,
        "filter_category_id": category_id,
        "filter_query": query,
        "fq": "".join(f"&{k}={v}" for k, v in (("account", account_id), ("category", category_id), ("q", quote(query))) if v),
        # 股利、貸款／質押利息記在各自的頁面，不在明細裡；摘要下方另外提示
        "module_totals": None if account_id or category_id or query
        else report_svc.module_totals(db, user.id, start, end),
    }


# ---------------------------------------------------------------- 表單


def _form_choices(db: Session, user: User) -> dict:
    return {
        "accounts": account_svc.list_accounts(db, user.id, active_only=True),
        "expense_tree": category_svc.tree(db, user.id, CategoryKind.EXPENSE, active_only=True),
        "income_tree": category_svc.tree(db, user.id, CategoryKind.INCOME, active_only=True),
        "cat_accounts": tx_svc.last_account_by_category(db, user.id),
    }


def _blank_form(request: Request, keep: dict | None = None, date: dt.date | None = None) -> dict:
    """新增用的空白表單：沿用上一筆的日期、種類、帳戶，方便連續記帳。"""
    keep = keep or {}
    return {
        "date": keep.get("date")
        or (date.isoformat() if date else None)
        or request.session.get("last_date")
        or dt.date.today().isoformat(),
        "type": keep.get("type") or request.session.get("last_type", TxType.EXPENSE.value),
        "amount": "",
        "account_id": keep.get("account_id") or request.session.get("last_account_id"),
        "to_account_id": None,
        "category_id": None,
        "note": "",
    }


def _raw_form(date, type_, amount, account_id, to_account_id, category_id, note) -> dict:
    def as_int(v: str) -> int | None:
        return int(v) if v and v.isdigit() else None

    return {
        "date": date,
        "type": type_ or TxType.EXPENSE.value,
        "amount": amount,
        "account_id": as_int(account_id),
        "to_account_id": as_int(to_account_id),
        "category_id": as_int(category_id),
        "note": note,
    }


def _service_kwargs(form: dict) -> dict:
    return {
        "date": opt_date(form["date"]),
        "type_": form["type"],
        "amount": form["amount"],
        "account_id": form["account_id"],
        "to_account_id": form["to_account_id"],
        "category_id": form["category_id"],
        "note": form["note"],
    }


def _sheet(request, db, user, *, form, state, tx=None, error=None, saved=None, status=200, refresh=False):
    year, mon, view, day = state
    ctx = _form_choices(db, user)
    # 已停用的帳戶另外列在最後：編輯舊紀錄、補舊帳時才選得到（例如 2017 年的第一銀行）；
    # 否則編輯一筆停用帳戶的紀錄，存檔時帳戶會被悄悄換掉
    shown = {a.id for a in ctx["accounts"]}
    ctx["inactive_accounts"] = [a for a in account_svc.list_accounts(db, user.id) if a.id not in shown]
    ctx.update(
        {
            "user": user, "form": form, "tx": tx, "error": error, "saved": saved,
            "month_str": f"{year:04d}-{mon:02d}", "view": view, "day": day,
        }
    )
    if refresh:  # 同時更新背後的清單或月曆（htmx out-of-band swap）
        db.expire_all()
        ctx.update(_month_ctx(db, user, year, mon, view=view, day=day, **_current_filter(request)))
        ctx["oob"] = True
    if is_htmx(request):
        # htmx 預設不替換 4xx 回應，所以錯誤也回 200，訊息顯示在表單裡
        return templates.TemplateResponse(request, "partials/tx_sheet.html", ctx)
    return templates.TemplateResponse(request, "tx_page.html", ctx, status_code=status)


def _current_filter(request: Request) -> dict:
    """背後頁面的帳戶／分類篩選（htmx 會帶上目前網址），更新清單時沿用，不要變回整個月份。"""
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(request.headers.get("HX-Current-URL", "")).query)
    return {"account_id": opt_int((q.get("account") or [""])[0]), "category_id": opt_int((q.get("category") or [""])[0]),
            "query": (q.get("q") or [""])[0]}


def _page_url(state) -> str:
    year, mon, view, day = state
    return f"/transactions?month={year:04d}-{mon:02d}&view={view}&day={day.isoformat()}"


# ---------------------------------------------------------------- 頁面


@router.get("/")
def home():
    return RedirectResponse("/transactions", status_code=303)


@router.get("/transactions")
def transactions_page(
    request: Request,
    month: str | None = None,
    view: str | None = None,
    day: str | None = None,
    account: str | None = None,
    category: str | None = None,
    q: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    year, mon, view, picked = _view_state(request, month, view, day)
    from app.services import recurring, reminders

    recurring.run_auto(db, user.id)  # 到期的「自動」固定收支先記下來
    ctx = _month_ctx(
        db, user, year, mon, view=view, day=picked,
        account_id=opt_int(account), category_id=opt_int(category), query=q,
    )
    ctx.update(
        {
            "user": user,
            "all_accounts": account_svc.list_accounts(db, user.id),
            "all_categories": category_svc.list_categories(db, user.id),
            "has_accounts": bool(account_svc.list_accounts(db, user.id, active_only=True)),
            "reminders": reminders.build(db, user.id),
        }
    )
    return templates.TemplateResponse(request, "transactions.html", ctx)


@router.get("/transactions/new")
def new_transaction(
    request: Request,
    month: str | None = None,
    view: str | None = None,
    day: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    state = _view_state(request, month, view, day)
    # 月曆模式下，預設日期是選中的那一天
    date = state[3] if state[2] == "calendar" else None
    return _sheet(request, db, user, form=_blank_form(request, date=date), state=state)


@router.post("/transactions")
def create_transaction(
    request: Request,
    month: str = Form(""),
    view: str = Form(""),
    day: str = Form(""),
    date: str = Form(""),
    type: str = Form(""),
    amount: str = Form(""),
    account_id: str = Form(""),
    to_account_id: str = Form(""),
    category_id: str = Form(""),
    note: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    state = _view_state(request, month, view, day)
    form = _raw_form(date, type, amount, account_id, to_account_id, category_id, note)
    try:
        tx = tx_svc.create(db, user.id, **_service_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _sheet(request, db, user, form=form, state=state, error=str(exc), status=422)

    request.session["last_date"] = form["date"]
    request.session["last_type"] = form["type"]
    request.session["last_account_id"] = form["account_id"]
    if not is_htmx(request):
        return RedirectResponse(_page_url(state), status_code=303)

    label = tx.category.name if tx.category else "轉帳"
    return _sheet(
        request, db, user,
        form=_blank_form(request, form),
        state=state,
        saved=f"已記下：{label} {tx.amount:,}",
        refresh=True,
    )


@router.get("/transactions/{tx_id}/edit")
def edit_transaction(
    request: Request,
    tx_id: int,
    month: str | None = None,
    view: str | None = None,
    day: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    tx = tx_svc.get(db, user.id, tx_id)
    state = _view_state(request, month or f"{tx.date:%Y-%m}", view, day)
    form = {
        "date": tx.date.isoformat(),
        "type": tx.type,
        "amount": tx.amount,
        "account_id": tx.account_id,
        "to_account_id": tx.to_account_id,
        "category_id": tx.category_id,
        "note": tx.note,
    }
    return _sheet(request, db, user, form=form, tx=tx, state=state)


def _after_change(request: Request, db: Session, user: User, state):
    """修改或刪除後：關閉視窗並更新清單或月曆（若從對帳單等其他頁打開，直接刷新該頁）。"""
    if not is_htmx(request):
        return RedirectResponse(_page_url(state), status_code=303)
    current_url = request.headers.get("HX-Current-URL", "")
    if current_url:
        current_path = urlsplit(current_url).path
        if current_path and current_path != "/transactions":
            return Response(status_code=204, headers={"HX-Refresh": "true"})
    year, mon, view, day = state
    db.expire_all()  # 剛改過的紀錄：分類、帳戶等關聯要重新讀，否則清單會顯示改之前的內容
    ctx = _month_ctx(db, user, year, mon, view=view, day=day, **_current_filter(request))
    ctx.update({"user": user, "oob": True})
    response = templates.TemplateResponse(request, "partials/tx_refresh.html", ctx)
    response.headers["HX-Trigger-After-Swap"] = "closeSheet"
    return response


@router.post("/transactions/{tx_id}")
def update_transaction(
    request: Request,
    tx_id: int,
    month: str = Form(""),
    view: str = Form(""),
    day: str = Form(""),
    date: str = Form(""),
    type: str = Form(""),
    amount: str = Form(""),
    account_id: str = Form(""),
    to_account_id: str = Form(""),
    category_id: str = Form(""),
    note: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    tx = tx_svc.get(db, user.id, tx_id)
    state = _view_state(request, month or f"{tx.date:%Y-%m}", view, day)
    form = _raw_form(date, type, amount, account_id, to_account_id, category_id, note)
    try:
        tx_svc.update(db, user.id, tx_id, **_service_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _sheet(request, db, user, form=form, tx=tx, state=state, error=str(exc), status=422)
    return _after_change(request, db, user, state)


@router.post("/transactions/{tx_id}/delete")
def delete_transaction(
    request: Request,
    tx_id: int,
    month: str = Form(""),
    view: str = Form(""),
    day: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    tx = tx_svc.get(db, user.id, tx_id)
    state = _view_state(request, month or f"{tx.date:%Y-%m}", view, day)
    tx_svc.delete(db, user.id, tx_id)
    return _after_change(request, db, user, state)
