"""股票頁：持股、損益、每月總額與明細。"""

import datetime as dt
import json
from decimal import Decimal
from itertools import groupby

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import PLEDGE_EVENT_LABELS, STOCK_KIND_LABELS, AccountType, StockKind, User
from app.services import accounts as account_svc
from app.services import pledges as pledge_svc
from app.services import stocks as stock_svc
from app.services.common import ServiceError
from app.web import done, is_htmx, opt_date, parse_month, shift_month, templates

router = APIRouter(prefix="/stocks")

FMT = {
    "fmt_int": stock_svc.fmt_int,
    "fmt_price": stock_svc.fmt_price,
    "fmt_pct": stock_svc.fmt_pct,
    "fmt_shares": stock_svc.fmt_shares,
    "cur_sign": {"USD": "US$", "JPY": "¥"},
    "levels": {"danger": ("expense", "低於 130%，可能被追繳"), "warn": ("", "低於 166%，留意"), "ok": ("income", ""), "": ("muted", "")},
    "kinds": STOCK_KIND_LABELS,
}


def _sheet(request: Request, db: Session, user: User, *, form: dict, trade=None, error=None, blocked=False):
    accounts = stock_svc.settlement_accounts(db, user.id, trade.account_id if trade else None)
    # 給表單的 JavaScript 試算手續費用
    fee_rules = {
        a.id: {"discount": str(stock_svc.discount_of(a)), "min": a.stock_min_fee, "fixed": a.stock_fixed_fee,
               "settle": a.stock_settle} for a in accounts
    }
    names = stock_svc.names(db, user.id)
    # 給 JavaScript 判斷當沖：某帳戶|代號|日期 → 當天還能配對的買進股數（編輯時不算自己）
    day_buys = stock_svc.day_buy_map(db, user.id, exclude_id=trade.id if trade else None)
    ctx = {
        "user": user, "form": form, "trade": trade, "error": error, "blocked": blocked, "accounts": accounts,
        "fee_rules": json.dumps(fee_rules), "day_buys": json.dumps(day_buys), "names": names,
        "cash_accounts": [a for a in account_svc.list_accounts(db, user.id)
                          if a.type in (AccountType.BANK, AccountType.STORED_VALUE)
                          and (a.is_active or (trade and a.id == trade.cash_account_id))],
        "recent_symbols": stock_svc.recent_symbols(db, user.id), "markets": stock_svc.MARKETS, "names_json": json.dumps(names, ensure_ascii=False),
        **FMT,
    }
    template = "partials/stock_sheet.html" if is_htmx(request) else "stock_page.html"
    return templates.TemplateResponse(request, template, ctx)


def _form_from(trade=None, default_account=None) -> dict:
    if trade is None:
        return {
            "kind": StockKind.BUY.value, "date": dt.date.today().isoformat(), "account_id": default_account,
            "symbol": "", "name": "", "shares": "", "price": "", "fee": "", "tax": "", "amount": "", "note": "",
            "currency": "TWD", "rate": "", "twd_amount": "", "cash_account_id": "",
            "ex_date": "", "per_share": "", "div_fee": "10",
        }
    if trade.is_foreign:
        from app.services.fx import from_cents

        def money(c):
            return format(from_cents(c).normalize(), "f") if c else ""
        return {
            "kind": trade.kind, "date": trade.date.isoformat(), "account_id": trade.account_id,
            "symbol": trade.symbol, "name": trade.name, "shares": stock_svc.fmt_shares(trade.qty).replace(",", "")
            if trade.kind != StockKind.CASH_DIVIDEND else "",
            "price": trade.price, "fee": money(trade.fx_fee), "tax": money(trade.fx_tax),
            "amount": money(trade.fx_amount) if trade.kind == StockKind.CASH_DIVIDEND else "", "note": trade.note,
            "currency": trade.currency, "rate": trade.fx_rate, "twd_amount": str(trade.amount),
            "cash_account_id": "", "ex_date": "", "per_share": "", "div_fee": "10",
        }
    return {
        "kind": trade.kind, "date": trade.date.isoformat(), "account_id": trade.account_id,
        "symbol": trade.symbol, "name": trade.name, "shares": trade.shares or "",
        "price": trade.price, "fee": trade.fee, "tax": trade.tax,
        "amount": trade.amount if trade.kind == StockKind.CASH_DIVIDEND else "", "note": trade.note,
        "currency": "TWD", "rate": "", "twd_amount": "", "cash_account_id": trade.cash_account_id or "",
        "ex_date": trade.ex_date.isoformat() if trade.ex_date else "", "per_share": trade.div_per_share,
        "div_fee": "10" if trade.div_fee is None else str(trade.div_fee),
    }


def _raw(**kw) -> dict:
    acc = kw.get("account_id") or ""
    kw["account_id"] = int(acc) if str(acc).isdigit() else None
    to = kw.get("cash_account_id") or ""
    kw["cash_account_id"] = int(to) if str(to).isdigit() else ""
    return kw


def _kwargs(raw: dict) -> dict:
    out = dict(raw)
    out["date"] = opt_date(raw["date"])
    out["ex_date"] = opt_date(raw.get("ex_date") or "")
    out.pop("multi", None)
    return out


# ---------------------------------------------------------------- 頁面


# 走勢圖的期間：參數值 → (標籤, 月數；None＝全部)
TREND_RANGES = {"1": ("1 年", 12), "2": ("2 年", 24), "5": ("5 年", 60), "all": ("全部", None)}


def _view(view: str, db: Session, user: User) -> dict:
    """股票頁要看哪些交割帳戶：
    ""＝你自己的全部帳戶；"managed"＝代管帳戶全部（幫別人操作，不算進你的資產）；"a<帳戶id>"＝只看某一個帳戶。"""
    account = None
    if view.startswith("a") and view[1:].isdigit():
        try:
            account = account_svc.get(db, user.id, int(view[1:]))
        except ServiceError:
            account, view = None, ""
    elif view != "managed":
        view = ""
    managed = bool(account.managed) if account else view == "managed"
    return {
        "view": view, "account": account, "account_id": account.id if account else None, "managed": managed,
        "vq": f"&view={view}" if view else "", "vs": f"?view={view}" if view else "",
    }


@router.get("")
def stocks_page(
    request: Request, month: str | None = None, view: str = "", tr: str = "2",
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    v = _view(view, db, user)
    scope = {"managed": v["managed"], "account_id": v["account_id"]}
    year, mon = parse_month(month)
    tr = tr if tr in TREND_RANGES else "2"
    from app.services import stock_deposits as dep_svc

    from app.services import stock_rebates as rb_svc

    principal = dep_svc.total(db, user.id, **scope)
    rebates = rb_svc.total(db, user.id, **scope)
    trend_chart = stock_svc.trend_chart(stock_svc.trend(db, user.id, TREND_RANGES[tr][1], **scope))
    ov = stock_svc.overview(db, user.id, **scope)
    year_stats = stock_svc.year_stats(db, user.id, year, **scope)
    stat = year_stats[mon - 1]
    trades = list(reversed(stock_svc.trades_in_month(db, user.id, year, mon, **scope)))
    book, realized = stock_svc.build_book(stock_svc.list_trades(db, user.id, **scope))
    tab_accounts = stock_svc.trading_accounts(db, user.id)
    own = [a for a in tab_accounts if not a.managed]
    managed_accs = [a for a in tab_accounts if a.managed]
    in_view = (lambda st: st.pledge.account_id == v["account_id"]) if v["account_id"] else (lambda st: True)
    open_pledges = [st for st in pledge_svc.states(db, user.id) if in_view(st)]
    closed = [st for st in pledge_svc.states(db, user.id, include_closed=True) if st.is_closed and in_view(st)]
    by_date = [(d, list(items)) for d, items in groupby(trades, key=lambda t: t.date)]
    py, pm = shift_month(year, mon, -1)
    ny, nm = shift_month(year, mon, 1)
    return templates.TemplateResponse(
        request,
        "stocks.html",
        {
            "day_trades": book.day_trades, "user": user, "ov": ov, "stat": stat, "year_stats": year_stats,
            "year_totals": {
                "bought": sum(s.bought for s in year_stats), "sold": sum(s.sold for s in year_stats),
                "dividends": sum(s.dividends for s in year_stats), "fees": sum(s.fees for s in year_stats),
                "realized": sum((s.realized for s in year_stats), Decimal(0)),
                "count": sum(s.count for s in year_stats),
            },
            "has_year_data": any(s.count or s.end_value for s in year_stats),
            "year": year, "month": mon,
            "prev_month": f"{py:04d}-{pm:02d}", "next_month": f"{ny:04d}-{nm:02d}",
            "by_date": by_date, "realized": realized,
            "has_accounts": bool(stock_svc.settlement_accounts(db, user.id)),
            "all_symbols": stock_svc.search(db, user.id, **scope),
            "has_managed": stock_svc.has_managed(db, user.id), **v,
            "own_accounts": own, "managed_accounts": managed_accs,
            "show_tabs": len(own) > 1 or bool(managed_accs),
            "pledge": pledge_svc.Summary(open_pledges),
            "pledge_groups": pledge_svc.by_account(open_pledges),
            "closed_pledges": closed,
            "locked": pledge_svc.pledged_shares(db, user.id),
            "names_map": stock_svc.names(db, user.id),
            "principal": principal, "rebates": rebates,
            "trend": trend_chart, "tr": tr, "trend_ranges": TREND_RANGES,
            **FMT,
        },
    )


@router.get("/new")
def new_trade(
    request: Request, symbol: str = "", kind: str = "", account_id: int | None = None,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    accounts = stock_svc.settlement_accounts(db, user.id)
    ids = {a.id for a in accounts}
    last = next((t.account_id for t in reversed(stock_svc.list_trades(db, user.id)) if t.account_id in ids), None)
    # 從某個帳戶的頁籤按「記一筆」就預設那個帳戶
    preset = account_id if account_id in ids else None
    form = _form_from(default_account=preset or last or (accounts[0].id if accounts else None))
    if symbol:
        form["symbol"] = symbol.upper()
        form["name"] = stock_svc.names(db, user.id).get(symbol.upper(), "")
        form["currency"] = stock_svc.currency_of(db, user.id).get(symbol.upper(), "TWD")
    if kind in {k.value for k in StockKind}:
        form["kind"] = kind
    return _sheet(request, db, user, form=form)


def _back(request: Request) -> str:
    """存檔後回到原本在看的股票頁（帳戶頁籤、月份、個股頁…），不是一律回「全部」。"""
    from urllib.parse import urlsplit

    for header in ("HX-Current-URL", "referer"):
        url = urlsplit(request.headers.get(header, ""))
        path = url.path.rstrip("/")
        if path.startswith("/stocks") and path != "/stocks/new" and not path.endswith("/edit"):
            return path + (f"?{url.query}" if url.query else "")
    return "/stocks"


@router.post("")
def create_trade(
    request: Request,
    kind: str = Form(""), date: str = Form(""), account_id: str = Form(""), symbol: str = Form(""),
    name: str = Form(""), shares: str = Form(""), price: str = Form(""), fee: str = Form(""),
    tax: str = Form(""), amount: str = Form(""), note: str = Form(""),
    currency: str = Form("TWD"), rate: str = Form(""), twd_amount: str = Form(""),
    cash_account_id: str = Form(""), ex_date: str = Form(""), per_share: str = Form(""), div_fee: str = Form("10"),
    multi_account: list[str] = Form([]), multi_amount: list[str] = Form([]),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = _raw(kind=kind, date=date, account_id=account_id, symbol=symbol, name=name, shares=shares,
               price=price, fee=fee, tax=tax, amount=amount, note=note,
               currency=currency, rate=rate, twd_amount=twd_amount, cash_account_id=cash_account_id,
               ex_date=ex_date, per_share=per_share, div_fee=div_fee)
    if multi_account:  # 現金股利一次記好幾個證券戶
        raw["multi"] = dict(zip(multi_account, multi_amount))
        try:
            common = {k: v for k, v in _kwargs(raw).items() if k not in ("account_id", "amount")}
            stock_svc.create_dividends(db, user.id, items=[(int(a), v) for a, v in raw["multi"].items()],
                                       **common)
        except ServiceError as exc:
            return _sheet(request, db, user, form=raw, error=str(exc))
        return done(request, _back(request))
    try:
        stock_svc.create(db, user.id, **_kwargs(raw))
    except ServiceError as exc:
        return _sheet(request, db, user, form=raw, error=str(exc))
    return done(request, _back(request))


@router.get("/dividend-shares")
def dividend_shares(symbol: str = "", ex_date: str = "", user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    """除息日前一天各證券戶的持股（給股利表單自動算金額）。"""
    from fastapi.responses import JSONResponse

    try:
        d = opt_date(ex_date)
    except ServiceError:
        d = None
    code = stock_svc.normalize_symbol(symbol, "TWD")
    if d is None or not code:
        return JSONResponse({})
    return JSONResponse({str(a): str(n) for a, n in stock_svc.shares_before(db, user.id, code, d).items()})


# ---------------------------------------------------------------- 質押（放在 /{id} 之前）


def _pledge_choices(db: Session, user: User) -> dict:
    """可以質押的持股（扣掉已經質押的股數）與可撥款的銀行帳戶。"""
    ov = stock_svc.overview(db, user.id)
    locked = pledge_svc.pledged_shares(db, user.id)
    holdings = []
    acct = {g.account.id: g for g in pledge_svc.by_account(pledge_svc.states(db, user.id))}
    for p in ov.positions:
        h = p.holding
        free = h.shares - locked.get((h.account_id, h.symbol), 0)
        if free > 0:
            holdings.append({"key": f"{h.account_id}:{h.symbol}", "symbol": h.symbol, "name": h.name,
                             "account": p.account.name, "free": free,
                             "price": str(p.price) if p.price is not None else "",
                             # 整戶維持率要連同這個證券戶已經質押的部分一起算
                             "acct_principal": acct[h.account_id].principal if h.account_id in acct else 0,
                             "acct_collateral": str(acct[h.account_id].collateral_value) if h.account_id in acct else "0"})
    banks = [a for a in account_svc.list_accounts(db, user.id, active_only=True) if a.type == "bank"]
    return {"holdings": holdings, "banks": banks}


def _pledge_detail(request: Request, db: Session, user: User, pledge, error=None, event_form=None, changed=False):
    st = pledge_svc.state_of(pledge, price=stock_svc.latest_price(db, user.id, pledge.symbol))
    banks = [a for a in account_svc.list_accounts(db, user.id, active_only=True) if a.type == "bank"]
    return templates.TemplateResponse(
        request, "partials/pledge_sheet.html",
        {"user": user, "st": st, "p": pledge, "banks": banks, "error": error,
         "acct": pledge_svc.account_summary(db, user.id, pledge.account_id),
         "event_labels": PLEDGE_EVENT_LABELS, "name": stock_svc.names(db, user.id).get(pledge.symbol, ""),
         "ef": event_form or {"kind": "interest", "date": dt.date.today().isoformat(), "amount": "",
                              "shares": "", "account_id": pledge.loan_account_id, "note": ""},
         **FMT},
        # 資料有變動：關掉視窗時刷新背後的頁面（app.js）
        headers={"HX-Trigger": "dataChanged"} if changed else None,
    )


@router.get("/pledges/new")
def new_pledge(request: Request, symbol: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _pledge_choices(db, user)
    form = {"holding": next((h["key"] for h in ctx["holdings"] if h["symbol"] == symbol.upper()), ""),
            "shares": "", "principal": "", "loan_account_id": ctx["banks"][0].id if ctx["banks"] else None,
            "rate": "", "lender": "", "date": dt.date.today().isoformat(), "note": ""}
    return templates.TemplateResponse(
        request, "partials/pledge_new_sheet.html", {"user": user, "form": form, "error": None, **ctx, **FMT}
    )


@router.post("/pledges")
def create_pledge(
    request: Request,
    holding: str = Form(""), shares: str = Form(""), principal: str = Form(""), loan_account_id: str = Form(""),
    rate: str = Form(""), lender: str = Form(""), date: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    form = {"holding": holding, "shares": shares, "principal": principal,
            "loan_account_id": int(loan_account_id) if loan_account_id.isdigit() else None,
            "rate": rate, "lender": lender, "date": date, "note": note}
    try:
        account_part, _, symbol = holding.partition(":")
        pledge_svc.create(
            db, user.id, date=opt_date(date), account_id=int(account_part) if account_part.isdigit() else None,
            symbol=symbol, shares=shares, principal=principal, loan_account_id=form["loan_account_id"],
            rate=rate, lender=lender, note=note,
        )
    except ServiceError as exc:
        return templates.TemplateResponse(
            request, "partials/pledge_new_sheet.html",
            {"user": user, "form": form, "error": str(exc), **_pledge_choices(db, user), **FMT},
        )
    return done(request, "/stocks#pledges")


@router.get("/pledges/{pledge_id}")
def pledge_detail(request: Request, pledge_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id))


@router.post("/pledges/{pledge_id}/events")
def add_pledge_event(
    request: Request, pledge_id: int,
    kind: str = Form(""), date: str = Form(""), amount: str = Form(""), shares: str = Form(""),
    account_id: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    acc = int(account_id) if account_id.isdigit() else None
    try:
        pledge_svc.add_event(db, user.id, pledge_id, kind=kind, date=opt_date(date), amount=amount,
                             shares=shares, account_id=acc, note=note)
    except ServiceError as exc:
        ef = {"kind": kind, "date": date, "amount": amount, "shares": shares, "account_id": acc, "note": note}
        return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), str(exc), ef)
    return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), changed=True)


@router.post("/pledges/{pledge_id}/close")
def close_pledge(
    request: Request, pledge_id: int,
    date: str = Form(""), account_id: str = Form(""), interest: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    """一鍵解除質押：還清借款＋解除全部股數。"""
    acc = int(account_id) if account_id.isdigit() else None
    try:
        pledge_svc.close_out(db, user.id, pledge_id, date=opt_date(date), account_id=acc, interest=interest)
    except ServiceError as exc:
        return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), str(exc))
    return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), changed=True)


@router.post("/pledges/events/{event_id}/delete")
def delete_pledge_event(request: Request, event_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.models import StockPledgeEvent

    event = db.get(StockPledgeEvent, event_id)
    pledge_id = event.pledge_id if event and event.user_id == user.id else None
    try:
        pledge = pledge_svc.delete_event(db, user.id, event_id)
    except ServiceError as exc:
        if pledge_id is None:
            raise
        return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), str(exc))
    return _pledge_detail(request, db, user, pledge, changed=True)


@router.post("/pledges/{pledge_id}")
def update_pledge(
    request: Request, pledge_id: int, rate: str = Form(""), lender: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    try:
        pledge = pledge_svc.update(db, user.id, pledge_id, rate=rate, lender=lender, note=note)
    except ServiceError as exc:
        return _pledge_detail(request, db, user, pledge_svc.get(db, user.id, pledge_id), str(exc))
    return _pledge_detail(request, db, user, pledge)


@router.post("/pledges/{pledge_id}/delete")
def delete_pledge(request: Request, pledge_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    pledge_svc.delete(db, user.id, pledge_id)
    return done(request, "/stocks#pledges")


# ---------------------------------------------------------------- 查詢與個股（放在 /{id} 之前）


@router.get("/search")
def search_page(request: Request, q: str = "", view: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    v = _view(view, db, user)
    hits = stock_svc.search(db, user.id, q, managed=v["managed"], account_id=v["account_id"])
    exact = [h for h in hits if h.symbol == q.strip().upper()]
    if q.strip() and (exact or len(hits) == 1):
        return RedirectResponse(f"/stocks/symbol/{(exact or hits)[0].symbol}{v['vs']}", status_code=303)
    return templates.TemplateResponse(
        request, "stock_search.html", {"user": user, "q": q, "hits": hits, **v, **FMT},
    )


@router.get("/symbol/{symbol}")
def symbol_page(request: Request, symbol: str, view: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    v = _view(view, db, user)
    summary = stock_svc.symbol_summary(db, user.id, symbol, managed=v["managed"], account_id=v["account_id"])
    if summary is None:
        raise ServiceError(f"沒有 {symbol.upper()} 的交易紀錄")
    pledge_states = [st for st in pledge_svc.states(db, user.id, include_closed=True)
                     if st.pledge.symbol == summary.symbol
                     and (v["account_id"] is None or st.pledge.account_id == v["account_id"])]
    acct = {g.account.id: g for g in pledge_svc.by_account(pledge_svc.states(db, user.id))}
    return templates.TemplateResponse(
        request, "stock_symbol.html",
        {"user": user, "s": summary, "pledge_states": [] if v["managed"] else pledge_states,
         "acct_sums": acct, **v, **FMT}
    )


# ---------------------------------------------------------------- 更新股價（放在 /{id} 之前）


@router.get("/price")
def price_sheet(request: Request, symbol: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    found = stock_svc.latest_price(db, user.id, symbol)
    return templates.TemplateResponse(
        request, "partials/stock_price_sheet.html",
        {"user": user, "symbol": symbol, "name": stock_svc.names(db, user.id).get(symbol, ""),
         "current": stock_svc.fmt_price(found[0]) if found else "", "today": dt.date.today(), "error": None},
    )


@router.post("/price")
def save_price(
    request: Request, symbol: str = Form(""), date: str = Form(""), price: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    try:
        stock_svc.set_price(db, user.id, symbol, opt_date(date), price)
    except ServiceError as exc:
        db.rollback()
        return templates.TemplateResponse(
            request, "partials/stock_price_sheet.html",
            {"user": user, "symbol": symbol, "name": "", "current": price, "today": dt.date.today(), "error": str(exc)},
        )
    return done(request, _back(request))


# ---------------------------------------------------------------- 編輯、刪除


# ---------------------------------------------------------------- 申購


def _sub_form(sub=None, account_id=None) -> dict:
    if sub is None:
        return {"date": dt.date.today().isoformat(), "account_id": account_id, "symbol": "", "name": "",
                "count": "1", "shares": "1000", "price": "", "deducted": "", "result": "pending",
                "refund_date": "", "refund": "", "note": ""}
    return {"date": sub.date.isoformat(), "account_id": sub.account_id, "symbol": sub.symbol, "name": sub.name,
            "count": str(sub.count), "shares": str(sub.shares or ""), "price": sub.price, "deducted": str(sub.deducted),
            "result": sub.result, "refund_date": sub.refund_date.isoformat() if sub.refund_date else "",
            "refund": "" if sub.refund is None else str(sub.refund), "note": sub.note}


def _sub_sheet(request, db, user, *, form, sub=None, error=None, blocked=False):
    from app.models import SUBSCRIPTION_RESULT_LABELS

    accounts = stock_svc.settlement_accounts(db, user.id, sub.account_id if sub else None)
    if form.get("account_id") is None and accounts:
        form["account_id"] = accounts[0].id
    return templates.TemplateResponse(request, "partials/subscription_sheet.html", {
        "user": user, "form": form, "sub": sub, "error": error, "blocked": blocked, "accounts": accounts,
        "results": SUBSCRIPTION_RESULT_LABELS, "names_json": json.dumps(stock_svc.names(db, user.id), ensure_ascii=False),
    })


@router.get("/subscriptions")
def subscriptions_page(request: Request, year: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.models import SUBSCRIPTION_RESULT_LABELS
    from app.services import subscriptions as sub_svc

    stats = sub_svc.year_stats(db, user.id)
    years = [s.year for s in stats]
    y = int(year) if year.isdigit() else (years[0] if years else dt.date.today().year)
    items = sub_svc.list_all(db, user.id, year=y)
    by_month = [(m, list(g)) for m, g in groupby(items, key=lambda s: s.date.month)]
    return templates.TemplateResponse(request, "stock_subscriptions.html", {
        "user": user, "stats": stats, "year": y, "years": years, "by_month": by_month,
        "stat": next((s for s in stats if s.year == y), None), "labels": SUBSCRIPTION_RESULT_LABELS,
        "has_accounts": bool(stock_svc.settlement_accounts(db, user.id)), **FMT,
    })


@router.get("/subscriptions/new")
def new_subscription(request: Request, account_id: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _sub_sheet(request, db, user, form=_sub_form(account_id=int(account_id) if account_id.isdigit() else None))


@router.get("/subscriptions/{sub_id}/edit")
def edit_subscription(request: Request, sub_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import subscriptions as sub_svc

    sub = sub_svc.get(db, user.id, sub_id)
    return _sub_sheet(request, db, user, form=_sub_form(sub), sub=sub)


def _sub_kwargs(form: dict) -> dict:
    return {
        "date": opt_date(form["date"]), "account_id": form["account_id"], "symbol": form["symbol"],
        "name": form["name"], "count": form["count"], "shares": form["shares"], "price": form["price"],
        "deducted": form["deducted"], "result": form["result"], "refund_date": opt_date(form["refund_date"]),
        "refund": form["refund"], "note": form["note"],
    }


def _sub_post_form(date, account_id, symbol, name, count, shares, price, deducted, result, refund_date, refund, note):
    return {"date": date, "account_id": int(account_id) if account_id.isdigit() else None, "symbol": symbol,
            "name": name, "count": count, "shares": shares, "price": price, "deducted": deducted, "result": result,
            "refund_date": refund_date, "refund": refund, "note": note}


@router.post("/subscriptions")
def create_subscription(
    request: Request,
    date: str = Form(""), account_id: str = Form(""), symbol: str = Form(""), name: str = Form(""),
    count: str = Form("1"), shares: str = Form(""), price: str = Form(""), deducted: str = Form(""),
    result: str = Form("pending"), refund_date: str = Form(""), refund: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    from app.services import subscriptions as sub_svc

    form = _sub_post_form(date, account_id, symbol, name, count, shares, price, deducted, result, refund_date, refund, note)
    try:
        sub = sub_svc.create(db, user.id, **_sub_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _sub_sheet(request, db, user, form=form, error=str(exc))
    return done(request, f"/stocks/subscriptions?year={sub.date.year}")


@router.post("/subscriptions/{sub_id}")
def update_subscription(
    request: Request, sub_id: int,
    date: str = Form(""), account_id: str = Form(""), symbol: str = Form(""), name: str = Form(""),
    count: str = Form("1"), shares: str = Form(""), price: str = Form(""), deducted: str = Form(""),
    result: str = Form("pending"), refund_date: str = Form(""), refund: str = Form(""), note: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    from app.services import subscriptions as sub_svc

    form = _sub_post_form(date, account_id, symbol, name, count, shares, price, deducted, result, refund_date, refund, note)
    try:
        sub = sub_svc.update(db, user.id, sub_id, **_sub_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _sub_sheet(request, db, user, form=form, sub=sub_svc.get(db, user.id, sub_id), error=str(exc))
    return done(request, f"/stocks/subscriptions?year={sub.date.year}")


@router.post("/subscriptions/{sub_id}/delete")
def delete_subscription(request: Request, sub_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import subscriptions as sub_svc

    sub = sub_svc.get(db, user.id, sub_id)
    year = sub.date.year
    try:
        sub_svc.delete(db, user.id, sub_id)
    except ServiceError as exc:
        sub = sub_svc.get(db, user.id, sub_id)
        return _sub_sheet(request, db, user, form=_sub_form(sub), sub=sub, error=str(exc), blocked=True)
    return done(request, f"/stocks/subscriptions?year={year}")


# ---------------------------------------------------------------- 投入本金（入金紀錄）


def _dep_form(dep=None, account_id=None) -> dict:
    if dep is None:
        return {"date": dt.date.today().isoformat(), "account_id": account_id, "amount": "", "kind": "in", "note": ""}
    return {"date": dep.date.isoformat() if dep.date else "", "account_id": dep.account_id,
            "amount": str(abs(dep.amount)), "kind": "in" if dep.amount > 0 else "out", "note": dep.note}


def _dep_sheet(request, db, user, *, form, dep=None, error=None, view=""):
    accounts = stock_svc.settlement_accounts(db, user.id, dep.account_id if dep else None)
    if form.get("account_id") is None and accounts:
        form["account_id"] = accounts[0].id
    return templates.TemplateResponse(request, "partials/deposit_sheet.html", {
        "user": user, "form": form, "dep": dep, "error": error, "accounts": accounts, "view": view,
    })


@router.get("/deposits")
def deposits_page(request: Request, view: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_deposits as dep_svc

    v = _view(view, db, user)
    rows = dep_svc.list_all(db, user.id, managed=v["managed"], account_id=v["account_id"])
    groups = []
    for acc_id, items in groupby(sorted(rows, key=lambda d: d.account.sort_order), key=lambda d: d.account_id):
        items = list(items)
        groups.append({"account": items[0].account, "rows": items, "total": sum(d.amount for d in items)})
    tab_accounts = stock_svc.trading_accounts(db, user.id)
    return templates.TemplateResponse(request, "stock_deposits.html", {
        "user": user, "groups": groups, "total": sum(d.amount for d in rows),
        "own_accounts": [a for a in tab_accounts if not a.managed],
        "managed_accounts": [a for a in tab_accounts if a.managed],
        "has_accounts": bool(stock_svc.settlement_accounts(db, user.id)), **v, **FMT,
    })


@router.get("/deposits/new")
def new_deposit(request: Request, account_id: str = "", view: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _dep_sheet(request, db, user, form=_dep_form(account_id=int(account_id) if account_id.isdigit() else None), view=view)


@router.get("/deposits/{dep_id}/edit")
def edit_deposit(request: Request, dep_id: int, view: str = "",
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_deposits as dep_svc

    dep = dep_svc.get(db, user.id, dep_id)
    return _dep_sheet(request, db, user, form=_dep_form(dep), dep=dep, view=view)


def _dep_kwargs(form: dict) -> dict:
    amount = str(form["amount"]).strip()
    if amount and form["kind"] == "out":
        amount = f"-({amount})"
    return {"account_id": form["account_id"], "date": opt_date(form["date"]), "amount": amount, "note": form["note"]}


def _dep_done(request, view: str):
    return done(request, "/stocks/deposits" + (f"?view={view}" if view else ""))


@router.post("/deposits")
def create_deposit(
    request: Request, date: str = Form(""), account_id: str = Form(""), amount: str = Form(""),
    kind: str = Form("in"), note: str = Form(""), view: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    from app.services import stock_deposits as dep_svc

    form = {"date": date, "account_id": int(account_id) if account_id.isdigit() else None, "amount": amount,
            "kind": kind, "note": note}
    try:
        if form["account_id"] is None:
            raise ServiceError("請選帳戶")
        dep_svc.create(db, user.id, **_dep_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _dep_sheet(request, db, user, form=form, error=str(exc), view=view)
    return _dep_done(request, view)


@router.post("/deposits/{dep_id}")
def update_deposit(
    request: Request, dep_id: int, date: str = Form(""), account_id: str = Form(""), amount: str = Form(""),
    kind: str = Form("in"), note: str = Form(""), view: str = Form(""),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    from app.services import stock_deposits as dep_svc

    form = {"date": date, "account_id": int(account_id) if account_id.isdigit() else None, "amount": amount,
            "kind": kind, "note": note}
    try:
        if form["account_id"] is None:
            raise ServiceError("請選帳戶")
        dep_svc.update(db, user.id, dep_id, **_dep_kwargs(form))
    except ServiceError as exc:
        db.rollback()
        return _dep_sheet(request, db, user, form=form, dep=dep_svc.get(db, user.id, dep_id), error=str(exc), view=view)
    return _dep_done(request, view)


@router.post("/deposits/{dep_id}/delete")
def delete_deposit(request: Request, dep_id: int, view: str = Form(""),
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_deposits as dep_svc

    dep_svc.delete(db, user.id, dep_id)
    return _dep_done(request, view)


# ---------------------------------------------------------------- 手續費折讓


def _rb_form(r=None, account_id=None) -> dict:
    if r is None:
        return {"date": dt.date.today().isoformat(), "account_id": account_id, "amount": "", "note": ""}
    return {"date": r.date.isoformat(), "account_id": r.account_id, "amount": str(r.amount), "note": r.note}


def _rb_sheet(request, db, user, *, form, rebate=None, error=None, view=""):
    accounts = stock_svc.settlement_accounts(db, user.id, rebate.account_id if rebate else None)
    if form.get("account_id") is None and accounts:
        form["account_id"] = accounts[0].id
    return templates.TemplateResponse(request, "partials/rebate_sheet.html", {
        "user": user, "form": form, "rebate": rebate, "error": error, "accounts": accounts, "view": view,
    })


@router.get("/rebates")
def rebates_page(request: Request, view: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_rebates as rb_svc

    v = _view(view, db, user)
    rows = rb_svc.list_all(db, user.id, managed=v["managed"], account_id=v["account_id"])
    years = [(y, list(items)) for y, items in groupby(rows, key=lambda r: r.date.year)]
    tab_accounts = stock_svc.trading_accounts(db, user.id)
    return templates.TemplateResponse(request, "stock_rebates.html", {
        "user": user, "years": [{"year": y, "rows": items, "total": sum(r.amount for r in items)} for y, items in years],
        "total": sum(r.amount for r in rows),
        "own_accounts": [a for a in tab_accounts if not a.managed],
        "managed_accounts": [a for a in tab_accounts if a.managed],
        "has_accounts": bool(stock_svc.settlement_accounts(db, user.id)), **v, **FMT,
    })


@router.get("/rebates/new")
def new_rebate(request: Request, account_id: str = "", view: str = "",
               user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _rb_sheet(request, db, user, form=_rb_form(account_id=int(account_id) if account_id.isdigit() else None), view=view)


@router.get("/rebates/{rebate_id}/edit")
def edit_rebate(request: Request, rebate_id: int, view: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_rebates as rb_svc

    r = rb_svc.get(db, user.id, rebate_id)
    return _rb_sheet(request, db, user, form=_rb_form(r), rebate=r, view=view)


def _rb_done(request, view: str):
    return done(request, "/stocks/rebates" + (f"?view={view}" if view else ""))


def _rb_save(request, db, user, rebate_id, date, account_id, amount, note, view):
    from app.services import stock_rebates as rb_svc

    form = {"date": date, "account_id": int(account_id) if account_id.isdigit() else None, "amount": amount, "note": note}
    try:
        if form["account_id"] is None:
            raise ServiceError("請選帳戶")
        kw = {"account_id": form["account_id"], "date": opt_date(date), "amount": amount, "note": note}
        if rebate_id is None:
            rb_svc.create(db, user.id, **kw)
        else:
            rb_svc.update(db, user.id, rebate_id, **kw)
    except ServiceError as exc:
        db.rollback()
        r = rb_svc.get(db, user.id, rebate_id) if rebate_id is not None else None
        return _rb_sheet(request, db, user, form=form, rebate=r, error=str(exc), view=view)
    return _rb_done(request, view)


@router.post("/rebates")
def create_rebate(request: Request, date: str = Form(""), account_id: str = Form(""), amount: str = Form(""),
                  note: str = Form(""), view: str = Form(""),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _rb_save(request, db, user, None, date, account_id, amount, note, view)


@router.post("/rebates/{rebate_id}")
def update_rebate(request: Request, rebate_id: int, date: str = Form(""), account_id: str = Form(""),
                  amount: str = Form(""), note: str = Form(""), view: str = Form(""),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _rb_save(request, db, user, rebate_id, date, account_id, amount, note, view)


@router.post("/rebates/{rebate_id}/delete")
def delete_rebate(request: Request, rebate_id: int, view: str = Form(""),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.services import stock_rebates as rb_svc

    rb_svc.delete(db, user.id, rebate_id)
    return _rb_done(request, view)


@router.get("/{trade_id}/edit")
def edit_trade(request: Request, trade_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    trade = stock_svc.get(db, user.id, trade_id)
    return _sheet(request, db, user, form=_form_from(trade), trade=trade)


@router.post("/{trade_id}")
def update_trade(
    request: Request, trade_id: int,
    kind: str = Form(""), date: str = Form(""), account_id: str = Form(""), symbol: str = Form(""),
    name: str = Form(""), shares: str = Form(""), price: str = Form(""), fee: str = Form(""),
    tax: str = Form(""), amount: str = Form(""), note: str = Form(""),
    currency: str = Form("TWD"), rate: str = Form(""), twd_amount: str = Form(""),
    cash_account_id: str = Form(""), ex_date: str = Form(""), per_share: str = Form(""), div_fee: str = Form("10"),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    raw = _raw(kind=kind, date=date, account_id=account_id, symbol=symbol, name=name, shares=shares,
               price=price, fee=fee, tax=tax, amount=amount, note=note,
               currency=currency, rate=rate, twd_amount=twd_amount, cash_account_id=cash_account_id,
               ex_date=ex_date, per_share=per_share, div_fee=div_fee)
    try:
        stock_svc.update(db, user.id, trade_id, **_kwargs(raw))
    except ServiceError as exc:
        return _sheet(request, db, user, form=raw, trade=stock_svc.get(db, user.id, trade_id), error=str(exc))
    return done(request, _back(request))


@router.post("/{trade_id}/delete")
def delete_trade(request: Request, trade_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        stock_svc.delete(db, user.id, trade_id)
    except ServiceError as exc:
        trade = stock_svc.get(db, user.id, trade_id)
        return _sheet(request, db, user, form=_form_from(trade), trade=trade, error=str(exc), blocked=True)
    return done(request, _back(request))

