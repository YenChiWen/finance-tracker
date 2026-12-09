import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import ACCOUNT_TYPE_ICONS, ACCOUNT_TYPE_LABELS, LIABILITY_TYPES, UNTRACKABLE_TYPES, AccountType, User
from app.services import accounts as account_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from app.web import opt_date, opt_int, parse_month, shift_month, templates

router = APIRouter(prefix="/accounts")

# 每種帳戶的說明，以及表單要顯示哪些欄位、欄位怎麼稱呼
TYPE_INFO = {
    AccountType.CASH: {
        "desc": "錢包裡的現金",
        "name_label": "名稱", "name_placeholder": "現金", "name_default": "現金",
        "balance_label": "目前有多少現金",
    },
    AccountType.BANK: {
        "desc": "存款帳戶、數位帳戶",
        "name_label": "帳戶名稱", "name_placeholder": "例如：台新 Richart",
        "institution_label": "銀行", "institution_placeholder": "例如：台新銀行",
        "balance_label": "目前餘額",
        "purposes": True,
    },
    AccountType.STORED_VALUE: {
        "desc": "LINE Pay、悠遊卡、一卡通",
        "name_label": "名稱", "name_placeholder": "例如：LINE Pay",
        "balance_label": "目前餘額",
    },
    AccountType.CREDIT_CARD: {
        "desc": "刷卡消費，之後繳卡費",
        "name_label": "卡片名稱", "name_placeholder": "例如：玉山 Pi 卡",
        "institution_label": "發卡銀行", "institution_placeholder": "例如：玉山銀行",
        "balance_label": "目前還沒繳的金額", "balance_hint": "沒有欠款就填 0",
        "card": True,
    },
    AccountType.LOAN: {
        "desc": "房貸、信貸、學貸",
        "name_label": "貸款名稱", "name_placeholder": "例如：房貸",
        "institution_label": "銀行", "institution_placeholder": "例如：第一銀行",
        "balance_label": "目前還欠多少", "balance_hint": "還本金時，用「轉帳」從銀行轉到這個帳戶",
    },
    AccountType.PROPERTY: {
        "desc": "房屋、土地、車子",
        "name_label": "名稱", "name_placeholder": "例如：OO社區",
        "balance_label": "目前價值（購入價或估價）",
        "balance_hint": "房貸請另外新增「貸款」帳戶；價值變動時到帳戶頁按「更新價值」",
    },
    AccountType.OTHER_ASSET: {
        "desc": "押金、會錢、其他",
        "name_label": "名稱", "name_placeholder": "例如：租屋押金",
        "balance_label": "目前金額",
        "balance_hint": "借給別人的錢請到「貸款」頁記成借出",
    },
}

# 不動產、貸款改用各自的頁面（/properties、/loans），新增帳戶時不再列出；舊的這兩種帳戶仍然可以用
TYPE_ORDER = [
    AccountType.CASH, AccountType.BANK, AccountType.STORED_VALUE,
    AccountType.OTHER_ASSET, AccountType.CREDIT_CARD,
]


def _type(value: str | None) -> AccountType | None:
    try:
        return AccountType(value) if value else None
    except ValueError:
        return None


def _shown_balance(type_: str, stored: int) -> int:
    """負債帳戶在畫面上用正數表示欠款。"""
    return -stored if type_ in LIABILITY_TYPES else stored


def _stored_balance(type_: str, shown: int) -> int:
    return -abs(shown) if type_ in LIABILITY_TYPES else shown


def _edit_form(acc) -> dict:
    return {
        "name": acc.name,
        "institution": acc.institution,
        "balance": _shown_balance(acc.type, acc.opening_balance),
        "opening_date": acc.opening_date.isoformat() if acc.opening_date else "",
        "statement_day": acc.statement_day or "",
        "due_day": acc.due_day or "",
        "default_payment_account_id": acc.default_payment_account_id,
        "note": acc.note,
        "use_fx": acc.use_fx,
        "use_stock": acc.use_stock,
        "stock_fee_discount": acc.stock_fee_discount,
        "stock_min_fee": acc.stock_min_fee,
        "stock_fixed_fee": acc.stock_fixed_fee if acc.stock_fixed_fee is not None else "",
        "stock_settle": acc.stock_settle,
        "untracked": not acc.track_balance,
        "managed": acc.managed,
    }


def _form_page(request, db, user, *, type_, form, acc=None, error=None, status=200):
    return templates.TemplateResponse(
        request,
        "account_form.html",
        {
            "user": user,
            "type": type_,
            "type_label": ACCOUNT_TYPE_LABELS[type_],
            "type_icon": ACCOUNT_TYPE_ICONS[type_],
            "info": TYPE_INFO[type_],
            "can_untrack": type_ in UNTRACKABLE_TYPES,
            "form": form,
            "acc": acc,
            "pay_accounts": [
                a for a in account_svc.list_accounts(db, user.id, active_only=True)
                if a.type not in LIABILITY_TYPES
            ],
            "tx_count": account_svc.transaction_count(db, user.id, acc.id) if acc else 0,
            "current_balance": account_svc.balances(db, user.id).get(acc.id, 0) if acc else 0,
            "today": dt.date.today(),
            "error": error,
        },
        status_code=status,
    )


def _parse(type_, name, institution, balance, opening_date, statement_day, due_day, payment_id, note,
           use_fx: str = "", use_stock: str = "", stock_fee_discount: str = "1", stock_min_fee: str = "20",
           untracked: str = "", managed: str = "", stock_fixed_fee: str = "", stock_settle: str = "TWD") -> dict:
    is_card = type_ == AccountType.CREDIT_CARD
    return {
        "name": name,
        "type_": type_.value,
        "institution": institution,
        "opening_balance": _stored_balance(type_, opt_int(balance.replace(",", "").strip() or "0") or 0),
        "opening_date": opt_date(opening_date),
        "statement_day": opt_int(statement_day) if is_card else None,
        "due_day": opt_int(due_day) if is_card else None,
        "default_payment_account_id": opt_int(payment_id) if is_card else None,
        "note": note,
        "use_fx": bool(use_fx) and type_ == AccountType.BANK,
        "use_stock": bool(use_stock) and type_ == AccountType.BANK,
        "stock_fee_discount": _discount(stock_fee_discount),
        "stock_min_fee": opt_int(str(stock_min_fee).strip()) if str(stock_min_fee).strip() else 20,
        "stock_fixed_fee": opt_int(str(stock_fixed_fee).strip()) if str(stock_fixed_fee).strip() else None,
        "stock_settle": "FX" if stock_settle == "FX" else "TWD",
        "track_balance": not (bool(untracked) and type_ in UNTRACKABLE_TYPES),
        "managed": bool(managed) and type_ == AccountType.BANK,
    }


def _discount(value: str) -> str:
    """手續費折數：可以填 0.6、6（折）或 60（%）。"""
    text = str(value or "").strip().replace("折", "").replace("%", "")
    if not text:
        return "1"
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ServiceError("手續費折數格式不正確") from exc
    if number > 10:
        number = number / 100  # 60 → 0.6
    elif number > 1:
        number = number / 10  # 6 → 0.6
    if not 0 < number <= 1:
        raise ServiceError("手續費折數必須在 0 到 1 之間，例如 0.6")
    return format(number.normalize(), "f")


# ---------------------------------------------------------------- 列表


@router.post("/reorder")
def reorder_accounts(ids: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """帳戶頁拖曳排序後送來的新順序（逗號分隔的 id）。"""
    order = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    try:
        account_svc.reorder(db, user.id, order)
    except ServiceError as exc:
        db.rollback()
        return Response(str(exc), status_code=400)
    return Response(status_code=204)


@router.get("")
def accounts_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    accounts = account_svc.list_accounts(db, user.id)
    balances = account_svc.balances(db, user.id)
    active = [a for a in accounts if a.is_active]
    # 現金不算進資產合計（和資產負債表一致）
    tracked = [a for a in active if a.counts and a.type != AccountType.CASH]
    groups = []
    for t in TYPE_ORDER:
        items = [a for a in active if a.type == t]
        if items:
            subtotal = sum(balances.get(a.id, 0) for a in items if a.counts)
            if t in LIABILITY_TYPES:  # 負債群組顯示「欠多少」
                groups.append((ACCOUNT_TYPE_LABELS[t], items, f"欠 {-subtotal:,}"))
            elif t == AccountType.CASH or not any(a.counts for a in items):
                groups.append((ACCOUNT_TYPE_LABELS[t], items, ""))
            else:
                groups.append((ACCOUNT_TYPE_LABELS[t], items, f"{subtotal:,}"))
    assets = sum(balances.get(a.id, 0) for a in tracked if balances.get(a.id, 0) > 0)
    debts = sum(balances.get(a.id, 0) for a in tracked if balances.get(a.id, 0) < 0)
    return templates.TemplateResponse(
        request,
        "accounts.html",
        {
            "user": user,
            "groups": groups,
            "inactive": [a for a in accounts if not a.is_active],
            "balances": balances,
            "assets": assets,
            "debts": -debts,
            "net": assets + debts,
            "liability_types": LIABILITY_TYPES,
            "untrackable": UNTRACKABLE_TYPES,
        },
    )


# ---------------------------------------------------------------- 新增


@router.get("/new")
def new_account(
    request: Request,
    type: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    type_ = _type(type)
    if type_ is None:
        return templates.TemplateResponse(
            request,
            "account_type_pick.html",
            {
                "user": user,
                "types": [(t, ACCOUNT_TYPE_ICONS[t], ACCOUNT_TYPE_LABELS[t], TYPE_INFO[t]["desc"]) for t in TYPE_ORDER],
            },
        )
    form = {
        "name": TYPE_INFO[type_].get("name_default", ""),
        "institution": "",
        "balance": "",
        "opening_date": dt.date.today().isoformat(),
        "statement_day": "",
        "due_day": "",
        "default_payment_account_id": None,
        "note": "",
        "use_fx": False,
        "use_stock": False,
        "stock_fee_discount": "1",
        "stock_min_fee": 20,
        "stock_fixed_fee": "",
        "stock_settle": "TWD",
        "untracked": False,
        "managed": False,
    }
    return _form_page(request, db, user, type_=type_, form=form)


@router.post("/new")
def create_account(
    request: Request,
    type: str = Form(...),
    name: str = Form(""),
    institution: str = Form(""),
    balance: str = Form(""),
    opening_date: str = Form(""),
    statement_day: str = Form(""),
    due_day: str = Form(""),
    default_payment_account_id: str = Form(""),
    note: str = Form(""),
    use_fx: str = Form(""),
    use_stock: str = Form(""),
    stock_fee_discount: str = Form("1"),
    stock_min_fee: str = Form("20"),
    stock_fixed_fee: str = Form(""),
    stock_settle: str = Form("TWD"),
    untracked: str = Form(""),
    managed: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    type_ = _type(type) or AccountType.BANK
    raw = {
        "name": name, "institution": institution, "balance": balance, "opening_date": opening_date,
        "statement_day": statement_day, "due_day": due_day,
        "default_payment_account_id": opt_int(default_payment_account_id) if default_payment_account_id.isdigit() else None,
        "note": note, "use_fx": bool(use_fx), "use_stock": bool(use_stock),
        "stock_fee_discount": stock_fee_discount, "stock_min_fee": stock_min_fee, "stock_fixed_fee": stock_fixed_fee, "stock_settle": stock_settle, "untracked": bool(untracked),
        "managed": bool(managed),
    }
    try:
        fields = _parse(type_, name, institution, balance, opening_date, statement_day, due_day,
                        default_payment_account_id, note, use_fx,
                        use_stock, stock_fee_discount, stock_min_fee, untracked, managed, stock_fixed_fee, stock_settle)
        account_svc.create(db, user.id, **fields)
    except ServiceError as exc:
        db.rollback()
        return _form_page(request, db, user, type_=type_, form=raw, error=str(exc), status=400)
    return RedirectResponse("/accounts", status_code=303)


# ---------------------------------------------------------------- 編輯


@router.get("/{account_id}/statement")
def account_statement(
    request: Request, account_id: int, month: str = "", user: User = Depends(current_user), db: Session = Depends(get_db),
):
    """單一帳戶的存摺式明細：所有進出（含股票、換匯、質押、貸款）和每筆之後的餘額。"""
    from app.services import statement as st_svc

    year, mon = parse_month(month)
    start, end = tx_svc.month_range(year, mon)
    try:
        st = st_svc.statement(db, user.id, account_id, start, end)
    except ServiceError:
        return RedirectResponse("/accounts", status_code=303)
    py, pm = shift_month(year, mon, -1)
    ny, nm = shift_month(year, mon, 1)
    return templates.TemplateResponse(request, "account_statement.html", {
        "user": user, "st": st, "acc": st.account, "year": year, "month": mon,
        "prev_month": f"{py:04d}-{pm:02d}", "next_month": f"{ny:04d}-{nm:02d}",
        "is_card": st.account.type == AccountType.CREDIT_CARD,
        "liability": st.account.type in LIABILITY_TYPES,
    })


@router.get("/{account_id}/edit")
def edit_account(
    request: Request, account_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    acc = account_svc.get(db, user.id, account_id)
    form = _edit_form(acc)
    return _form_page(request, db, user, type_=AccountType(acc.type), form=form, acc=acc)


@router.post("/{account_id}")
def update_account(
    request: Request,
    account_id: int,
    name: str = Form(""),
    institution: str = Form(""),
    balance: str = Form(""),
    opening_date: str = Form(""),
    statement_day: str = Form(""),
    due_day: str = Form(""),
    default_payment_account_id: str = Form(""),
    note: str = Form(""),
    use_fx: str = Form(""),
    use_stock: str = Form(""),
    stock_fee_discount: str = Form("1"),
    stock_min_fee: str = Form("20"),
    stock_fixed_fee: str = Form(""),
    stock_settle: str = Form("TWD"),
    untracked: str = Form(""),
    managed: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    acc = account_svc.get(db, user.id, account_id)
    type_ = AccountType(acc.type)
    try:
        fields = _parse(type_, name, institution, balance, opening_date, statement_day, due_day,
                        default_payment_account_id, note, use_fx,
                        use_stock, stock_fee_discount, stock_min_fee, untracked, managed, stock_fixed_fee, stock_settle)
        account_svc.update(db, user.id, account_id, **fields)
    except ServiceError as exc:
        db.rollback()
        raw = {
            "name": name, "institution": institution, "balance": balance, "opening_date": opening_date,
            "statement_day": statement_day, "due_day": due_day,
            "default_payment_account_id": opt_int(default_payment_account_id) if default_payment_account_id.isdigit() else None,
            "note": note, "use_fx": bool(use_fx), "use_stock": bool(use_stock),
        "stock_fee_discount": stock_fee_discount, "stock_min_fee": stock_min_fee, "stock_fixed_fee": stock_fixed_fee, "stock_settle": stock_settle, "untracked": bool(untracked),
        "managed": bool(managed),
        }
        return _form_page(request, db, user, type_=type_, form=raw, acc=acc, error=str(exc), status=400)
    return RedirectResponse("/accounts", status_code=303)


@router.post("/{account_id}/toggle")
def toggle_account(account_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = account_svc.get(db, user.id, account_id)
    account_svc.update(db, user.id, account_id, is_active=not acc.is_active)
    return RedirectResponse("/accounts", status_code=303)


@router.post("/{account_id}/delete")
def delete_account(
    request: Request, account_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    try:
        account_svc.delete(db, user.id, account_id)
    except ServiceError as exc:
        db.rollback()
        acc = account_svc.get(db, user.id, account_id)
        return _form_page(
            request, db, user, type_=AccountType(acc.type), form=_edit_form(acc),
            acc=acc, error=str(exc), status=400,
        )
    return RedirectResponse("/accounts", status_code=303)


@router.post("/{account_id}/revalue")
def revalue_account(
    request: Request,
    account_id: int,
    value: str = Form(""),
    date: str = Form(""),
    note: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        tx_svc.revalue(db, user.id, account_id, opt_date(date), value, note)
    except ServiceError as exc:
        db.rollback()
        acc = account_svc.get(db, user.id, account_id)
        return _form_page(
            request, db, user, type_=AccountType(acc.type), form=_edit_form(acc),
            acc=acc, error=str(exc), status=400,
        )
    return RedirectResponse("/accounts", status_code=303)
