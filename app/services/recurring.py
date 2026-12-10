"""固定收支：每月固定的收入、支出、轉帳。

到期時：設成「自動」的直接記下；其他的在明細頁提醒，按「記下」才記（金額可以先改）。
"""

import calendar
import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select, update as sa_update
from sqlalchemy.orm import Session

from app.models import RecurringRule, TxType
from app.services import accounts as account_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError, parse_amount


def on_day(year: int, month: int, day: int) -> dt.date:
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def following(d: dt.date, day: int) -> dt.date:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return on_day(y, m, day)


def first_on_or_after(start: dt.date, day: int) -> dt.date:
    d = on_day(start.year, start.month, day)
    return d if d >= start else following(d, day)


def list_rules(db: Session, user_id: int) -> list[RecurringRule]:
    return list(db.scalars(
        select(RecurringRule).where(RecurringRule.user_id == user_id)
        .order_by(RecurringRule.is_active.desc(), RecurringRule.day, RecurringRule.id)
    ))


def get(db: Session, user_id: int, rule_id: int) -> RecurringRule:
    rule = db.get(RecurringRule, rule_id)
    if rule is None or rule.user_id != user_id:
        raise ServiceError("找不到這個固定收支")
    return rule


def _apply(db: Session, user_id: int, rule: RecurringRule, *, name, type_, amount, account_id, to_account_id,
           category_id, day, start_date, end_date, auto, note) -> None:
    name = (name or "").strip()
    if not name:
        raise ServiceError("請輸入名稱，例如「薪資」「壽險」")
    if type_ not in (TxType.EXPENSE, TxType.INCOME, TxType.TRANSFER):
        raise ServiceError("種類不正確")
    try:
        day = int(day)
    except (TypeError, ValueError) as exc:
        raise ServiceError("請輸入每月幾號") from exc
    if not 1 <= day <= 31:
        raise ServiceError("每月幾號必須在 1 到 31 之間")
    if not account_id:
        raise ServiceError("請選擇帳戶")
    account_svc.get(db, user_id, account_id)
    if type_ == TxType.TRANSFER:
        if not to_account_id or to_account_id == account_id:
            raise ServiceError("轉帳請選擇另一個轉入帳戶")
        account_svc.get(db, user_id, to_account_id)
        category_id = None
    else:
        to_account_id = None
        if not category_id:
            raise ServiceError("請選擇分類")
    if start_date is None:
        raise ServiceError("請選擇從哪一天開始")
    if end_date and end_date < start_date:
        raise ServiceError("結束日期不能早於開始日期")
    rule.name, rule.type, rule.amount = name, type_, parse_amount(amount)
    rule.account_id, rule.to_account_id, rule.category_id = account_id, to_account_id, category_id
    rule.day, rule.end_date, rule.auto, rule.note = day, end_date, bool(auto), note or ""
    rule.next_date = first_on_or_after(start_date, day)


def create(db: Session, user_id: int, **fields) -> RecurringRule:
    rule = RecurringRule(user_id=user_id)
    _apply(db, user_id, rule, **fields)
    db.add(rule)
    db.commit()
    return rule


def update(db: Session, user_id: int, rule_id: int, **fields) -> RecurringRule:
    rule = get(db, user_id, rule_id)
    _apply(db, user_id, rule, **fields)
    db.commit()
    return rule


def delete(db: Session, user_id: int, rule_id: int) -> None:
    db.delete(get(db, user_id, rule_id))
    db.commit()


def toggle(db: Session, user_id: int, rule_id: int, today: dt.date | None = None) -> RecurringRule:
    rule = get(db, user_id, rule_id)
    rule.is_active = not rule.is_active
    if rule.is_active:  # 重新啟用：從今天之後的下一期開始，不補記停用期間的
        rule.next_date = max(rule.next_date, first_on_or_after(today or dt.date.today(), rule.day))
    db.commit()
    return rule


def _finished(rule: RecurringRule) -> bool:
    return bool(rule.end_date and rule.next_date > rule.end_date)


def _claim_period(db: Session, user_id: int, rule: RecurringRule, expected_date: dt.date) -> bool:
    """用條件式更新推進 next_date，避免連點或並發請求重複記下同一期。"""
    nxt = following(expected_date, rule.day)
    res = db.execute(
        sa_update(RecurringRule)
        .where(
            RecurringRule.id == rule.id,
            RecurringRule.user_id == user_id,
            RecurringRule.next_date == expected_date,
        )
        .values(next_date=nxt)
    )
    if res.rowcount != 1:
        return False
    rule.next_date = nxt
    return True


def _record(db: Session, user_id: int, rule: RecurringRule, due: dt.date, amount=None) -> None:
    tx_svc.create(
        db, user_id, date=due, type_=rule.type, amount=amount if amount not in (None, "") else rule.amount,
        account_id=rule.account_id, to_account_id=rule.to_account_id, category_id=rule.category_id,
        note=rule.name if not rule.note else f"{rule.name} {rule.note}", commit=False,
    )


def run_auto(db: Session, user_id: int, today: dt.date | None = None) -> int:
    """把到期的「自動」項目記下來（每次打開明細頁時執行）。回傳記了幾筆。"""
    today = today or dt.date.today()
    n = 0
    for rule in list_rules(db, user_id):
        if not (rule.is_active and rule.auto and rule.account.is_active):
            continue
        while rule.next_date <= today and not _finished(rule):
            due = rule.next_date
            if not _claim_period(db, user_id, rule, due):
                break
            _record(db, user_id, rule, due)
            n += 1
    if n:
        db.commit()
    return n


@dataclass
class Due:
    rule: RecurringRule
    date: dt.date


def pending(db: Session, user_id: int, today: dt.date | None = None) -> list[Due]:
    """到期、還沒記的（非自動）項目，每個規則只列最早的一期。"""
    today = today or dt.date.today()
    return [Due(r, r.next_date) for r in list_rules(db, user_id)
            if r.is_active and not r.auto and r.next_date <= today and not _finished(r)]


def confirm(
    db: Session,
    user_id: int,
    rule_id: int,
    amount=None,
    expected_date: dt.date | None = None,
) -> bool:
    """記下這一期；若帶入 expected_date 且已推進過（例如連點兩下），直接略過不重複記帳。"""
    rule = get(db, user_id, rule_id)
    if expected_date is not None and rule.next_date != expected_date:
        return False
    if _finished(rule):
        raise ServiceError("這個固定收支已經結束了")
    due = rule.next_date
    if not _claim_period(db, user_id, rule, due):
        return False
    _record(db, user_id, rule, due, amount)
    db.commit()
    return True


def skip(
    db: Session,
    user_id: int,
    rule_id: int,
    expected_date: dt.date | None = None,
) -> bool:
    """這一期不記（例如這個月沒有這筆），直接跳到下一期。"""
    rule = get(db, user_id, rule_id)
    if expected_date is not None and rule.next_date != expected_date:
        return False
    if not _claim_period(db, user_id, rule, rule.next_date):
        return False
    db.commit()
    return True
