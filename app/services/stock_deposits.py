"""股票投入本金：一筆一筆的入金（或領回）紀錄，合計就是本金。不影響帳戶餘額。"""

import datetime as dt
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, StockDeposit
from app.services import accounts as account_svc
from app.services.common import ServiceError, eval_amount


def list_all(db: Session, user_id: int, managed: bool | None = False, account_id: int | None = None) -> list[StockDeposit]:
    """新的在前；日期不詳的排最後。"""
    stmt = select(StockDeposit).where(StockDeposit.user_id == user_id)
    if account_id is not None:
        stmt = stmt.where(StockDeposit.account_id == account_id)
    elif managed is not None:
        stmt = stmt.join(Account, StockDeposit.account_id == Account.id).where(Account.managed.is_(managed))
    rows = list(db.scalars(stmt).unique())
    rows.sort(key=lambda d: (d.date is not None, d.date or dt.date.min, d.id), reverse=True)
    return rows


def total(db: Session, user_id: int, managed: bool | None = False, account_id: int | None = None) -> int | None:
    """本金合計；一筆都沒有時回傳 None（畫面就不顯示報酬率）。"""
    rows = list_all(db, user_id, managed, account_id)
    return sum(d.amount for d in rows) if rows else None


def totals_by_account(db: Session, user_id: int) -> dict[int, int]:
    out: dict[int, int] = defaultdict(int)
    for d in list_all(db, user_id, managed=None):
        out[d.account_id] += d.amount
    return dict(out)


def get(db: Session, user_id: int, dep_id: int) -> StockDeposit:
    dep = db.get(StockDeposit, dep_id)
    if dep is None or dep.user_id != user_id:
        raise ServiceError("找不到這筆入金")
    return dep


def _fields(db: Session, user_id: int, account_id, date, amount, note) -> dict:
    acc = account_svc.get(db, user_id, int(account_id))
    if not acc.use_stock:
        raise ServiceError("這個帳戶沒有開股票功能")
    text = str(amount or "").strip()
    if not text:
        raise ServiceError("請輸入金額")
    value = int(eval_amount(text).to_integral_value())
    if value == 0:
        raise ServiceError("金額不能是 0")
    return {"account_id": acc.id, "date": date, "amount": value, "note": (note or "").strip()}


def create(db: Session, user_id: int, *, account_id, date, amount, note="") -> StockDeposit:
    dep = StockDeposit(user_id=user_id, **_fields(db, user_id, account_id, date, amount, note))
    db.add(dep)
    db.commit()
    return dep


def update(db: Session, user_id: int, dep_id: int, *, account_id, date, amount, note="") -> StockDeposit:
    dep = get(db, user_id, dep_id)
    for k, v in _fields(db, user_id, account_id, date, amount, note).items():
        setattr(dep, k, v)
    db.commit()
    return dep


def delete(db: Session, user_id: int, dep_id: int) -> None:
    db.delete(get(db, user_id, dep_id))
    db.commit()
