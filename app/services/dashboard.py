"""首頁儀表板：一打開就看到「今天要做什麼、現在狀況如何」。資料都來自各功能現成的計算。"""

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import AccountType, TxType
from app.services import accounts as account_svc
from app.services import recurring
from app.services import transactions as tx_svc


@dataclass
class Upcoming:
    date: dt.date
    icon: str
    title: str
    amount: int
    href: str


@dataclass
class Dashboard:
    today: dt.date
    shortcuts: list  # [(shortcut, 會不會先問)]
    reminders: list
    # 淨值
    net_worth: int
    assets: int
    liabilities: int
    net_change_month: int | None  # 和上個月底比
    trend: object | None
    # 本月收支
    income: int
    expense: int
    expense_top: list[tuple[str, int]]  # 本月支出最多的大類
    # 股票（自己的，不含代管）
    stock_value: Decimal
    stock_gain: Decimal  # 未實現 + 已實現 + 股利
    stock_principal: int | None
    # 現金與本月接下來要付的
    cash: int
    upcoming: list[Upcoming] = field(default_factory=list)

    @property
    def net_month(self) -> int:
        return self.income - self.expense

    @property
    def upcoming_total(self) -> int:
        return sum(u.amount for u in self.upcoming)

    @property
    def stock_return_pct(self) -> Decimal | None:
        return self.stock_gain / self.stock_principal * 100 if self.stock_principal else None


def _upcoming(db: Session, user_id: int, today: dt.date, reminders: list) -> list[Upcoming]:
    """這個月剩下的日子裡要付出去的：貸款、固定支出／轉帳、信用卡（提醒裡算好的金額）。"""
    from app.services import loans

    end = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    out = []
    for loan in loans.list_loans(db, user_id):
        if loan.is_lend or not loan.pay_day:
            continue
        st = loans.state_of(loan, today)
        if st.is_closed or any(p.date.year == today.year and p.date.month == today.month for p in loan.payments):
            continue
        d = recurring.on_day(today.year, today.month, loan.pay_day)
        if d > loan.date and st.next_payment:
            out.append(Upcoming(d, loan.icon, loan.name, st.next_payment, f"/loans/{loan.id}"))
    for rule in recurring.list_rules(db, user_id):
        if rule.is_active and rule.type != TxType.INCOME and rule.next_date <= end:
            out.append(Upcoming(rule.next_date, "🔁", rule.name, rule.amount, f"/recurring/{rule.id}/edit"))
    for r in reminders:
        if r.icon == "💳" and r.amount:
            out.append(Upcoming(today, "💳", r.title.split(" 繳卡費")[0] + " 卡費", r.amount, r.href))
    out.sort(key=lambda u: u.date)
    return out


def build(db: Session, user_id: int, today: dt.date | None = None) -> Dashboard:
    from app.services import overview as overview_svc
    from app.services import reminders as reminder_svc
    from app.services import shortcuts as sc_svc
    from app.services import stock_deposits as dep_svc
    from app.services import stock_rebates as rb_svc
    from app.services import stocks

    today = today or dt.date.today()
    recurring.run_auto(db, user_id)
    reminders = reminder_svc.build(db, user_id, today)

    ov = overview_svc.build(db, user_id, 12, today)
    months = ov.trend.months if ov.trend else []
    change = ov.net_worth - months[-2].net if len(months) >= 2 else None

    start = today.replace(day=1)
    txs = tx_svc.list_between(db, user_id, start, today)
    income = sum(t.amount for t in txs if t.type == TxType.INCOME)
    expense = sum(t.amount for t in txs if t.type == TxType.EXPENSE)
    by_cat: dict[str, int] = {}
    for t in txs:
        if t.type == TxType.EXPENSE and t.category:
            top = t.category.parent.name if t.category.parent else t.category.name
            by_cat[top] = by_cat.get(top, 0) + t.amount
    top = sorted(by_cat.items(), key=lambda x: -x[1])[:4]

    sov = stocks.overview(db, user_id)
    balances = account_svc.balances(db, user_id, today)
    cash = sum(balances.get(a.id, 0) for a in account_svc.list_accounts(db, user_id)
               if a.type in (AccountType.BANK, AccountType.CASH) and not a.managed and a.track_balance
               and not a.name.startswith("現金（舊資料）"))

    return Dashboard(
        today=today,
        shortcuts=[(sc, sc_svc.needs_input(sc)) for sc in sc_svc.list_all(db, user_id)],
        reminders=reminders,
        net_worth=ov.net_worth, assets=ov.total_assets, liabilities=ov.total_liabilities,
        net_change_month=change, trend=ov.trend,
        income=income, expense=expense, expense_top=top,
        stock_value=sov.total_value, stock_gain=sov.unrealized + sov.realized + sov.dividends + rb_svc.total(db, user_id),
        stock_principal=dep_svc.total(db, user_id),
        cash=cash, upcoming=_upcoming(db, user_id, today, reminders),
    )
