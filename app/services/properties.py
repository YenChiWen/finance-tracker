"""不動產：購入、估價、出售，以及跟房貸的關係。

- 購入：從付款帳戶付出「購入價 + 購入費用」（資產換成另一種資產，不算支出）
- 估價：只改變資產價值，不算收入或支出
- 出售：售價扣掉出售費用存入帳戶；已實現損益 = 淨售價 − 總成本
- 房貸：在貸款裡選「擔保的不動產」，這裡就會算出淨值（市值 − 房貸餘額）與貸款成數
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PROPERTY_KINDS, Loan, Property, PropertyValue
from app.services import loans as loan_svc
from app.services.common import ServiceError


@dataclass
class PropertyState:
    prop: Property
    value: int | None  # 目前價值（還沒買或已經賣掉是 None）
    value_date: dt.date | None  # 最近一次估價的日期（None 表示用購入價）
    loans: list = field(default_factory=list)  # 擔保這筆不動產、還沒還完的貸款狀態

    @property
    def cost(self) -> int:
        return self.prop.price + self.prop.costs

    @property
    def is_sold(self) -> bool:
        return self.prop.sold_date is not None

    @property
    def unrealized(self) -> int | None:
        return None if self.value is None else self.value - self.cost

    @property
    def unrealized_pct(self) -> float | None:
        return self.unrealized / self.cost * 100 if self.unrealized is not None and self.cost else None

    @property
    def net_sale(self) -> int | None:
        return None if not self.is_sold else (self.prop.sale_price or 0) - self.prop.sale_costs

    @property
    def realized(self) -> int | None:
        return None if not self.is_sold else self.net_sale - self.cost

    @property
    def loan_balance(self) -> int:
        return sum(s.balance for s in self.loans)

    @property
    def equity(self) -> int | None:
        return None if self.value is None else self.value - self.loan_balance

    @property
    def ltv(self) -> float | None:
        """貸款成數（%）。"""
        return self.loan_balance / self.value * 100 if self.value and self.loan_balance else None

    @property
    def kind_label(self) -> str:
        return PROPERTY_KINDS.get(self.prop.kind, PROPERTY_KINDS["other"])[0]

    @property
    def icon(self) -> str:
        return PROPERTY_KINDS.get(self.prop.kind, PROPERTY_KINDS["other"])[1]


def value_at(prop: Property, as_of: dt.date) -> tuple[int | None, dt.date | None]:
    if as_of < prop.date or (prop.sold_date and as_of >= prop.sold_date):
        return None, None
    latest = None
    for v in prop.values:
        if v.date <= as_of:
            latest = v
    return (latest.value, latest.date) if latest else (prop.price, None)


def list_properties(db: Session, user_id: int) -> list[Property]:
    return list(db.scalars(
        select(Property).where(Property.user_id == user_id).order_by(Property.date, Property.id)
    ).unique())


def state_of(db: Session, prop: Property, as_of: dt.date | None = None) -> PropertyState:
    as_of = as_of or dt.date.today()
    value, vdate = value_at(prop, as_of)
    loans = db.scalars(select(Loan).where(Loan.property_id == prop.id, Loan.direction == "borrow")).unique()
    sts = [loan_svc.state_of(l, as_of) for l in loans if l.date <= as_of]
    return PropertyState(prop, value, vdate, [s for s in sts if not s.is_closed])


def states(db: Session, user_id: int, as_of: dt.date | None = None) -> list[PropertyState]:
    return [state_of(db, p, as_of) for p in list_properties(db, user_id)]


@dataclass
class Overview:
    held: list[PropertyState]
    sold: list[PropertyState]

    @property
    def value(self) -> int:
        return sum(s.value or 0 for s in self.held)

    @property
    def cost(self) -> int:
        return sum(s.cost for s in self.held)

    @property
    def loan_balance(self) -> int:
        return sum(s.loan_balance for s in self.held)

    @property
    def equity(self) -> int:
        return self.value - self.loan_balance


def overview(db: Session, user_id: int, today: dt.date | None = None) -> Overview:
    sts = states(db, user_id, today)
    return Overview([s for s in sts if not s.is_sold], [s for s in sts if s.is_sold])


# ---------------------------------------------------------------- 新增、修改、刪除


def get(db: Session, user_id: int, prop_id: int) -> Property:
    prop = db.get(Property, prop_id)
    if prop is None or prop.user_id != user_id:
        raise ServiceError("找不到這筆不動產")
    return prop


def _apply(db: Session, user_id: int, prop: Property, f: dict) -> None:
    name = (f.get("name") or "").strip()
    if not name:
        raise ServiceError("請輸入名稱")
    prop.name = name
    prop.kind = f.get("kind") if f.get("kind") in PROPERTY_KINDS else "home"
    prop.address = (f.get("address") or "").strip()
    if f.get("date") is None:
        raise ServiceError("請選擇購入日期")
    prop.date = f["date"]
    prop.price = loan_svc._int(f.get("price"), "購入價")
    prop.costs = loan_svc._int(f.get("costs"), "購入費用", allow_zero=True, blank=0)
    prop.pay_account_id = loan_svc._account(db, user_id, f.get("pay_account_id"), "付款帳戶")
    prop.note = (f.get("note") or "").strip()
    if prop.sold_date and prop.sold_date < prop.date:
        raise ServiceError("出售日期不能早於購入日期")


def create(db: Session, user_id: int, **fields) -> Property:
    prop = Property(user_id=user_id)
    _apply(db, user_id, prop, fields)
    db.add(prop)
    db.commit()
    return prop


def update(db: Session, user_id: int, prop_id: int, **fields) -> Property:
    prop = get(db, user_id, prop_id)
    try:
        _apply(db, user_id, prop, fields)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return prop


def delete(db: Session, user_id: int, prop_id: int) -> None:
    prop = get(db, user_id, prop_id)
    for loan in db.scalars(select(Loan).where(Loan.property_id == prop.id)).unique():
        loan.property_id = None
    db.delete(prop)
    db.commit()


def set_value(db: Session, user_id: int, prop_id: int, *, date, value, note="") -> PropertyValue:
    prop = get(db, user_id, prop_id)
    if date is None:
        raise ServiceError("請選擇日期")
    if date < prop.date:
        raise ServiceError("估價日期不能早於購入日期")
    amount = loan_svc._int(value, "價值")
    existing = next((v for v in prop.values if v.date == date), None)
    if existing:
        existing.value, existing.note = amount, (note or "").strip()
    else:
        existing = PropertyValue(user_id=user_id, date=date, value=amount, note=(note or "").strip())
        prop.values.append(existing)
    db.commit()
    return existing


def delete_value(db: Session, user_id: int, value_id: int) -> Property:
    v = db.get(PropertyValue, value_id)
    if v is None or v.user_id != user_id:
        raise ServiceError("找不到這筆估價")
    prop = v.prop
    prop.values.remove(v)
    db.commit()
    return prop


def sell(db: Session, user_id: int, prop_id: int, *, date, price, costs="", account_id=None) -> Property:
    prop = get(db, user_id, prop_id)
    if date is None:
        raise ServiceError("請選擇出售日期")
    if date < prop.date:
        raise ServiceError("出售日期不能早於購入日期")
    prop.sold_date = date
    prop.sale_price = loan_svc._int(price, "售價")
    prop.sale_costs = loan_svc._int(costs, "出售費用", allow_zero=True, blank=0)
    prop.sale_account_id = loan_svc._account(db, user_id, account_id, "入帳帳戶")
    db.commit()
    return prop


def unsell(db: Session, user_id: int, prop_id: int) -> Property:
    prop = get(db, user_id, prop_id)
    prop.sold_date = prop.sale_price = prop.sale_account_id = None
    prop.sale_costs = 0
    db.commit()
    return prop


# ---------------------------------------------------------------- 給帳戶、報表用


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    result: dict[int, int] = defaultdict(int)
    for p in list_properties(db, user_id):
        if p.pay_account_id and (as_of is None or p.date <= as_of):
            result[p.pay_account_id] -= p.price + p.costs
        if p.sold_date and p.sale_account_id and (as_of is None or p.sold_date <= as_of):
            result[p.sale_account_id] += (p.sale_price or 0) - p.sale_costs
    return dict(result)


def values_at(db: Session, user_id: int, as_of: dt.date) -> dict[int, int | None]:
    return {p.id: value_at(p, as_of)[0] for p in list_properties(db, user_id)}


def count_for_account(db: Session, user_id: int, account_id: int) -> int:
    return sum((p.pay_account_id == account_id) + (p.sale_account_id == account_id)
               for p in list_properties(db, user_id))
