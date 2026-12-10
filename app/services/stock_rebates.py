"""股票手續費折讓：券商每月退回的手續費。錢存進帳戶（影響餘額），算進股票總報酬，不算一般收入。"""

import datetime as dt

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, StockRebate
from app.services import accounts as account_svc
from app.services.common import ServiceError, eval_amount


def list_all(db: Session, user_id: int, managed: bool | None = False, account_id: int | None = None) -> list[StockRebate]:
    """新的在前。"""
    stmt = select(StockRebate).where(StockRebate.user_id == user_id)
    if account_id is not None:
        stmt = stmt.where(StockRebate.account_id == account_id)
    elif managed is not None:
        stmt = stmt.join(Account, StockRebate.account_id == Account.id).where(Account.managed.is_(managed))
    return list(db.scalars(stmt.order_by(StockRebate.date.desc(), StockRebate.id.desc())).unique())


def total(db: Session, user_id: int, managed: bool | None = False, account_id: int | None = None) -> int:
    stmt = select(func.coalesce(func.sum(StockRebate.amount), 0)).where(StockRebate.user_id == user_id)
    if account_id is not None:
        stmt = stmt.where(StockRebate.account_id == account_id)
    elif managed is not None:
        stmt = stmt.join(Account, StockRebate.account_id == Account.id).where(Account.managed.is_(managed))
    return int(db.scalar(stmt) or 0)


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """折讓存入帳戶（＋）。"""
    stmt = (
        select(StockRebate.account_id, func.sum(StockRebate.amount))
        .where(StockRebate.user_id == user_id)
        .group_by(StockRebate.account_id)
    )
    if as_of is not None:
        stmt = stmt.where(StockRebate.date <= as_of)
    return {acc_id: int(amt) for acc_id, amt in db.execute(stmt).all() if amt}


def get(db: Session, user_id: int, rebate_id: int) -> StockRebate:
    r = db.get(StockRebate, rebate_id)
    if r is None or r.user_id != user_id:
        raise ServiceError("找不到這筆折讓")
    return r


def _fields(db: Session, user_id: int, account_id, date, amount, note) -> dict:
    acc = account_svc.get(db, user_id, int(account_id))
    if not date:
        raise ServiceError("請選日期")
    text = str(amount or "").strip()
    if not text:
        raise ServiceError("請輸入金額")
    value = int(eval_amount(text).to_integral_value())
    if value <= 0:
        raise ServiceError("金額要大於 0")
    return {"account_id": acc.id, "date": date, "amount": value, "note": (note or "").strip()}


def create(db: Session, user_id: int, *, account_id, date, amount, note="") -> StockRebate:
    r = StockRebate(user_id=user_id, **_fields(db, user_id, account_id, date, amount, note))
    db.add(r)
    db.commit()
    return r


def update(db: Session, user_id: int, rebate_id: int, *, account_id, date, amount, note="") -> StockRebate:
    r = get(db, user_id, rebate_id)
    for k, v in _fields(db, user_id, account_id, date, amount, note).items():
        setattr(r, k, v)
    db.commit()
    return r


def delete(db: Session, user_id: int, rebate_id: int) -> None:
    db.delete(get(db, user_id, rebate_id))
    db.commit()
