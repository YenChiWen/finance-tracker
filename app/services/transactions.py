"""交易的新增、修改、刪除與查詢。網頁和匯入工具都透過這裡寫入。"""

import calendar
import datetime as dt

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Account, CategoryKind, Transaction, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services.common import ServiceError, parse_amount


def month_range(year: int, month: int) -> tuple[dt.date, dt.date]:
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, 1), dt.date(year, month, last)


def _validated_fields(
    db: Session,
    user_id: int,
    *,
    date: dt.date | None,
    type_: str,
    amount: str | int,
    account_id: int | None,
    to_account_id: int | None,
    category_id: int | None,
    note: str,
) -> dict:
    if date is None:
        raise ServiceError("請選擇日期")
    try:
        tx_type = TxType(type_)
    except ValueError as exc:
        raise ServiceError("交易種類不正確") from exc
    if tx_type == TxType.ADJUSTMENT:
        raise ServiceError("價值調整請到帳戶頁用「更新價值」")
    amount_int = parse_amount(amount)
    if account_id is None:
        raise ServiceError("請選擇帳戶")
    account_svc.get(db, user_id, account_id)

    if tx_type == TxType.TRANSFER:
        if to_account_id is None:
            raise ServiceError("轉帳請選擇轉入帳戶")
        if to_account_id == account_id:
            raise ServiceError("轉出和轉入不能是同一個帳戶")
        account_svc.get(db, user_id, to_account_id)
        category_id = None
    else:
        to_account_id = None
        if category_id is None:
            raise ServiceError("請選擇分類")
        cat = category_svc.get(db, user_id, category_id)
        expected = CategoryKind.EXPENSE if tx_type == TxType.EXPENSE else CategoryKind.INCOME
        if cat.kind != expected:
            raise ServiceError("分類和交易種類不符")

    return {
        "date": date,
        "type": tx_type.value,
        "amount": amount_int,
        "account_id": account_id,
        "to_account_id": to_account_id,
        "category_id": category_id,
        "note": (note or "").strip(),
    }


def create(
    db: Session,
    user_id: int,
    *,
    date: dt.date | None,
    type_: str,
    amount: str | int,
    account_id: int | None,
    to_account_id: int | None = None,
    category_id: int | None = None,
    note: str = "",
    import_source: str | None = None,
    commit: bool = True,
) -> Transaction:
    fields = _validated_fields(
        db,
        user_id,
        date=date,
        type_=type_,
        amount=amount,
        account_id=account_id,
        to_account_id=to_account_id,
        category_id=category_id,
        note=note,
    )
    tx = Transaction(user_id=user_id, import_source=import_source, **fields)
    db.add(tx)
    if commit:
        db.commit()
    else:
        db.flush()
    return tx


def get(db: Session, user_id: int, tx_id: int) -> Transaction:
    tx = db.get(Transaction, tx_id)
    if tx is None or tx.user_id != user_id or tx.deleted_at is not None:
        raise ServiceError("找不到這筆交易")
    return tx


def update(db: Session, user_id: int, tx_id: int, **kwargs) -> Transaction:
    tx = get(db, user_id, tx_id)
    fields = _validated_fields(db, user_id, **kwargs)
    for key, value in fields.items():
        setattr(tx, key, value)
    db.commit()
    return tx


def delete(db: Session, user_id: int, tx_id: int) -> None:
    """軟刪除：只做標記，資料仍在資料庫裡。"""
    tx = get(db, user_id, tx_id)
    tx.deleted_at = dt.datetime.now()
    db.commit()


def list_between(
    db: Session,
    user_id: int,
    start: dt.date,
    end: dt.date,
    account_id: int | None = None,
    category_id: int | None = None,
) -> list[Transaction]:
    stmt = select(Transaction).where(
        Transaction.user_id == user_id,
        Transaction.deleted_at.is_(None),
        Transaction.date >= start,
        Transaction.date <= end,
    )
    if account_id is not None:
        stmt = stmt.where(
            or_(Transaction.account_id == account_id, Transaction.to_account_id == account_id)
        )
    if category_id is not None:
        cat = category_svc.get(db, user_id, category_id)
        ids = [cat.id] + [
            c.id for c in category_svc.list_categories(db, user_id, cat.kind) if c.parent_id == cat.id
        ]
        stmt = stmt.where(Transaction.category_id.in_(ids))
    stmt = stmt.order_by(Transaction.date.desc(), Transaction.id.desc())
    return list(db.scalars(stmt).unique())


def matches(tx: Transaction, query: str) -> bool:
    """明細的關鍵字查詢：空白分開的每個字都要出現在備註、分類、帳戶名稱或金額裡。"""
    parts = [tx.note or "", str(tx.amount), f"{tx.amount:,}"]
    if tx.category:
        parts.append(tx.category.full_name)
    for acc in (tx.account, tx.to_account):
        if acc:
            parts.append(acc.name)
    text = " ".join(parts).lower()
    return all(word in text for word in query.lower().split())


def signed_amount_for(tx: Transaction, account: Account) -> int:
    """這筆交易對某個帳戶的影響（正數為增加）。"""
    if tx.type in (TxType.INCOME, TxType.ADJUSTMENT):
        return tx.amount
    if tx.type == TxType.EXPENSE:
        return -tx.amount
    return tx.amount if tx.to_account_id == account.id else -tx.amount


def revalue(
    db: Session, user_id: int, account_id: int, date: dt.date | None, value: str | int, note: str = ""
) -> Transaction | None:
    """把不動產、其他資產更新成目前的價值。

    記一筆「價值調整」補上差額；它只改變資產價值，不算收入或支出。
    價值沒有變動時不會新增任何紀錄，回傳 None。
    """
    acc = account_svc.get(db, user_id, account_id)
    if not acc.is_valued:
        raise ServiceError("只有不動產、其他資產可以更新價值")
    if date is None:
        raise ServiceError("請選擇日期")
    try:
        target = int(str(value).replace(",", "").strip())
    except ValueError as exc:
        raise ServiceError("價值必須是整數") from exc
    if target < 0:
        raise ServiceError("價值不能是負數")
    current = account_svc.balances(db, user_id, date).get(acc.id, 0)
    diff = target - current
    if diff == 0:
        return None
    tx = Transaction(
        user_id=user_id, date=date, type=TxType.ADJUSTMENT.value, amount=diff,
        account_id=acc.id, note=(note or "").strip() or "更新價值",
    )
    db.add(tx)
    db.commit()
    return tx


def last_account_by_category(db: Session, user_id: int) -> dict[int, int]:
    """每個分類（和它的大類）最近一次用的帳戶，給「記一筆」自動帶出帳戶用。"""
    from app.models import Account, Category

    rows = db.execute(
        select(Transaction.category_id, Transaction.account_id, Category.parent_id)
        .join(Category, Category.id == Transaction.category_id)
        .join(Account, Account.id == Transaction.account_id)
        .where(Transaction.user_id == user_id, Transaction.deleted_at.is_(None),
               Transaction.category_id.is_not(None), Account.is_active.is_(True))
        .order_by(Transaction.date.desc(), Transaction.id.desc())
        .limit(2000)
    )
    result: dict[int, int] = {}
    for cat_id, acc_id, parent_id in rows:
        result.setdefault(cat_id, acc_id)
        if parent_id:
            result.setdefault(parent_id, acc_id)
    return result


RECONCILE_NOTE = "月底對帳調整"
RECONCILE_TYPES = {"bank", "cash", "stored_value", "credit_card"}


def reconcile(
    db: Session, user_id: int, account_id: int, date: dt.date | None, value: str | int, note: str = ""
) -> Transaction | None:
    """把某帳戶在某天結束時的餘額對到實際金額（例如對帳單上的數字）。

    差額記成一筆「價值調整」（不算收入或支出）。同一天已經有對帳調整時直接改那一筆，
    不會越疊越多；調整後差額為 0 就刪掉它。信用卡輸入的是「還欠多少」（正數）。
    回傳調整那一筆（刪掉或不需要時回傳 None）。
    """
    acc = account_svc.get(db, user_id, account_id)
    if acc.type not in RECONCILE_TYPES:
        raise ServiceError("只有現金、銀行、電子支付和信用卡可以對帳調整")
    if date is None:
        raise ServiceError("請選擇日期")
    try:
        target = int(str(value).replace(",", "").strip())
    except ValueError as exc:
        raise ServiceError("金額必須是整數") from exc
    if acc.type == "credit_card":
        target = -target  # 欠款在帳上是負的餘額
    existing = reconcile_entry(db, user_id, acc.id, date)
    current = account_svc.balances(db, user_id, date).get(acc.id, 0)
    diff = target - current
    if diff == 0:
        return existing
    text = RECONCILE_NOTE + (f"：{note.strip()}" if (note or "").strip() else "")
    if existing:
        existing.note = text
        if existing.amount + diff == 0:
            existing.deleted_at = dt.datetime.now()  # 軟刪除；金額保持原樣（調整不能是 0）
            existing = None
        else:
            existing.amount += diff
    else:
        existing = Transaction(
            user_id=user_id, date=date, type=TxType.ADJUSTMENT.value, amount=diff, account_id=acc.id, note=text,
        )
        db.add(existing)
    db.commit()
    return existing


def reconcile_entry(db: Session, user_id: int, account_id: int, date: dt.date) -> Transaction | None:
    """某帳戶某天的月底對帳調整（沒有就回傳 None）。"""
    return db.scalars(
        select(Transaction).where(
            Transaction.user_id == user_id, Transaction.account_id == account_id, Transaction.date == date,
            Transaction.type == TxType.ADJUSTMENT.value, Transaction.deleted_at.is_(None),
            Transaction.note.like(f"{RECONCILE_NOTE}%"),
        )
    ).first()
