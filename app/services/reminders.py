"""明細頁最上方的提醒：固定收支到期、信用卡與貸款快到繳款日、股票質押維持率太低。"""

import datetime as dt
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models import AccountType, TxType
from app.services import accounts as account_svc
from app.services import recurring

SOON_DAYS = 5  # 幾天內到期就提醒


@dataclass
class Reminder:
    level: str  # "warn"（快到期／已到期）、"danger"（已過期、維持率不足）、"info"
    icon: str
    title: str
    sub: str
    href: str = ""
    rule_id: int | None = None  # 固定收支：可以直接「記下」「略過」
    amount: int | None = None
    due_date: dt.date | None = None


def _when(d: dt.date, today: dt.date) -> str:
    n = (d - today).days
    if n == 0:
        return "今天"
    if n == 1:
        return "明天"
    if n > 0:
        return f"{n} 天後（{d.month}/{d.day}）"
    return f"已過 {-n} 天（{d.month}/{d.day}）"


def _cards(db: Session, user_id: int, today: dt.date) -> list[Reminder]:
    """信用卡：上次結帳日的帳單金額，扣掉之後已繳的，還有剩就提醒。"""
    from app.services import transactions as tx_svc

    out = []
    for card in account_svc.list_accounts(db, user_id, active_only=True):
        if card.type != AccountType.CREDIT_CARD or not (card.statement_day and card.due_day):
            continue
        stmt = recurring.on_day(today.year, today.month, card.statement_day)
        if stmt > today:
            prev = stmt.replace(day=1) - dt.timedelta(days=1)
            stmt = recurring.on_day(prev.year, prev.month, card.statement_day)
        due = recurring.first_on_or_after(stmt + dt.timedelta(days=1), card.due_day)
        if (due - today).days > SOON_DAYS:
            continue
        billed = -account_svc.balances(db, user_id, stmt).get(card.id, 0)
        paid = sum(t.amount for t in tx_svc.list_between(db, user_id, stmt + dt.timedelta(days=1), today, card.id)
                   if t.type == TxType.TRANSFER and t.to_account_id == card.id)
        left = billed - paid
        if left > 0:
            out.append(Reminder("danger" if due < today else "warn", "💳", f"{card.name} 繳卡費 {left:,}",
                                f"繳款日 {_when(due, today)}", f"/transactions?account={card.id}", amount=left))
    return out


def _loans(db: Session, user_id: int, today: dt.date) -> list[Reminder]:
    from app.services import loans

    out = []
    for loan in loans.list_loans(db, user_id):
        if loan.is_lend or not loan.pay_day:
            continue
        st = loans.state_of(loan, today)
        if st.is_closed:
            continue
        for d in (recurring.on_day(today.year, today.month, loan.pay_day),
                  recurring.following(recurring.on_day(today.year, today.month, loan.pay_day), loan.pay_day)):
            if d <= loan.date or (d - today).days > SOON_DAYS:
                continue
            if any(p.date.year == d.year and p.date.month == d.month for p in loan.payments):
                continue  # 這個月已經繳了
            amt = st.next_payment
            out.append(Reminder("danger" if d < today else "warn", loan.icon,
                                f"{loan.name} 繳款{f' 約 {amt:,}' if amt else ''}",
                                f"繳款日 {_when(d, today)}，繳完到貸款頁記一筆", f"/loans/{loan.id}", amount=amt))
            break
    return out


def _pledges(db: Session, user_id: int, today: dt.date) -> list[Reminder]:
    from app.services import pledges

    out = []
    for st in pledges.states(db, user_id, today):
        if st.level in ("danger", "warn"):
            out.append(Reminder(st.level, "🔒", f"{st.pledge.symbol} 質押維持率 {st.ratio:.0f}%",
                                "低於 130% 可能被追繳" if st.level == "danger" else "接近追繳線，留意股價",
                                "/stocks#pledges"))
    return out


def build(db: Session, user_id: int, today: dt.date | None = None) -> list[Reminder]:
    today = today or dt.date.today()
    items = [
        Reminder("warn", r.rule.category.display_icon if r.rule.category else "🔁", f"{r.rule.name} {r.rule.amount:,}",
                 f"{'收入' if r.rule.type == TxType.INCOME else '轉帳' if r.rule.type == TxType.TRANSFER else '支出'}"
                 f" · {r.date.month}/{r.date.day} 到期 · {r.rule.account.name}",
                 f"/recurring/{r.rule.id}/edit", rule_id=r.rule.id, amount=r.rule.amount, due_date=r.date)
        for r in recurring.pending(db, user_id, today)
    ]
    items += _cards(db, user_id, today) + _loans(db, user_id, today) + _pledges(db, user_id, today)
    return items
