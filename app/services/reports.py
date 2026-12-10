"""報表：月報表與年度總表（取代原本試算表的年度總表）。"""

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from app.models import AccountType, Category, CategoryKind, Transaction, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import transactions as tx_svc
from app.services.transactions import month_range


@dataclass
class CategoryLine:
    category: Category
    amount: int
    href: str | None = None  # 不是一般分類時（例如股票股利），點下去要去的頁面
    children: list["CategoryLine"] = field(default_factory=list)


@dataclass
class MonthlyReport:
    year: int
    month: int
    income_total: int
    expense_total: int
    income_lines: list[CategoryLine]
    expense_lines: list[CategoryLine]
    balances: list[tuple]  # (account, 月初餘額, 月底餘額)

    @property
    def net(self) -> int:
        return self.income_total - self.expense_total


def _sum_by_category(
    db: Session, user_id: int, tx_type: str, start: dt.date, end: dt.date
) -> dict[int, int]:
    rows = db.execute(
        select(Transaction.category_id, func.sum(Transaction.amount))
        .where(
            Transaction.user_id == user_id,
            Transaction.deleted_at.is_(None),
            Transaction.type == tx_type,
            Transaction.date >= start,
            Transaction.date <= end,
        )
        .group_by(Transaction.category_id)
    )
    return {cid: int(total) for cid, total in rows}


def _build_lines(cats: list[Category], sums: dict[int, int]) -> list[CategoryLine]:
    """把各分類金額彙整成「大類（含小類明細）」，只留下有金額的項目。"""
    lines: dict[int, CategoryLine] = {}
    order: list[int] = []
    for cat in cats:
        top = cat.top
        if top.id not in lines:
            lines[top.id] = CategoryLine(top, 0)
            order.append(top.id)
    for cat in cats:
        amount = sums.get(cat.id, 0)
        if not amount:
            continue
        top_line = lines[cat.top.id]
        top_line.amount += amount
        top_line.children.append(CategoryLine(cat, amount))
    return sorted(
        (lines[i] for i in order if lines[i].amount),
        key=lambda line: -line.amount,
    )


def monthly(db: Session, user_id: int, year: int, month: int) -> MonthlyReport:
    start, end = month_range(year, month)
    income = _sum_by_category(db, user_id, TxType.INCOME, start, end)
    expense = _sum_by_category(db, user_id, TxType.EXPENSE, start, end)
    income_lines = _build_lines(category_svc.list_categories(db, user_id, CategoryKind.INCOME), income)
    # 股票的現金股利是投資收益，算進收入（紀錄本身在股票頁）
    dividends = _stock_dividends(db, user_id, start, end)
    if dividends:
        income_lines.append(CategoryLine(_DividendCategory(), dividends, href=f"/stocks?month={year:04d}-{month:02d}#month"))
        income_lines.sort(key=lambda line: -line.amount)
    expense_lines = _build_lines(
        category_svc.list_categories(db, user_id, CategoryKind.EXPENSE), expense
    )
    # 股票質押的利息算支出（紀錄本身在股票頁）
    pledge_interest = _pledge_interest(db, user_id, start, end)
    if pledge_interest:
        expense_lines.append(CategoryLine(_PledgeInterestCategory(), pledge_interest, href="/stocks#pledges"))
        expense_lines.sort(key=lambda line: -line.amount)
    # 貸款利息算支出、借給別人收到的利息算收入（紀錄本身在貸款頁）
    petty = _petty_cash(db, user_id, start, end)
    if petty:
        expense_lines.append(CategoryLine(_Pseudo(PETTY_LABEL, "👛"), petty,
                                          href=f"/transactions?month={year:04d}-{month:02d}"))
        expense_lines.sort(key=lambda line: -line.amount)
    loan_interest = _loan_interest(db, user_id, start, end)
    if loan_interest:
        expense_lines.append(CategoryLine(_Pseudo("貸款利息", "🏛️"), loan_interest, href="/loans"))
        expense_lines.sort(key=lambda line: -line.amount)
    lend_interest = _loan_interest(db, user_id, start, end, lend=True)
    if lend_interest:
        income_lines.append(CategoryLine(_Pseudo("借出利息", "🤝"), lend_interest, href="/loans"))
        income_lines.sort(key=lambda line: -line.amount)
    before = account_svc.balances(db, user_id, start - dt.timedelta(days=1))
    after = account_svc.balances(db, user_id, end)
    balances = [
        (acc, before.get(acc.id, 0), after.get(acc.id, 0))
        for acc in account_svc.list_accounts(db, user_id)
        if acc.counts and (acc.is_active or before.get(acc.id) or after.get(acc.id))
    ]
    return MonthlyReport(
        year=year,
        month=month,
        income_total=sum(income.values()) + dividends + lend_interest,
        expense_total=sum(expense.values()) + pledge_interest + loan_interest + petty,
        income_lines=income_lines,
        expense_lines=expense_lines,
        balances=balances,
    )


def module_totals(db: Session, user_id: int, start: dt.date, end: dt.date) -> tuple[int, int]:
    """不在明細裡、但算收支的項目（記在股票、貸款頁）：(收入, 支出)。"""
    income = _stock_dividends(db, user_id, start, end) + _loan_interest(db, user_id, start, end, lend=True)
    expense = _pledge_interest(db, user_id, start, end) + _loan_interest(db, user_id, start, end)
    return income, expense


PETTY_LABEL = "現金零用（未記明細）"


def _petty_cash(db: Session, user_id: int, start: dt.date, end: dt.date) -> int:
    """不追蹤餘額的帳戶（現金、LINE Pay）：轉進去的錢視為花掉。

    已經記了明細的支出照分類算；剩下沒記明細的（= 這段期間餘額增加的部分）列成一行支出，
    花的比轉進去的多時是負數。這樣支出合計就等於提款、儲值的金額。
    """
    untracked = [a for a in account_svc.list_accounts(db, user_id) if not a.track_balance]
    if not untracked:
        return 0
    before = account_svc.balances(db, user_id, start - dt.timedelta(days=1))
    after = account_svc.balances(db, user_id, end)
    total = 0
    for a in untracked:
        total += after.get(a.id, 0) - before.get(a.id, 0)
        if a.opening_date and start <= a.opening_date <= end:
            total -= a.opening_balance  # 期初金額不算
    return total


@dataclass
class YearRow:
    label: str
    months: list[int]  # 12 個月
    icon: str = ""

    @property
    def total(self) -> int:
        return sum(self.months)


@dataclass
class YearlyReport:
    year: int
    income_rows: list[YearRow]
    expense_rows: list[YearRow]
    income_total: YearRow
    expense_total: YearRow
    net: YearRow


def yearly(db: Session, user_id: int, year: int) -> YearlyReport:
    month_col = extract("month", Transaction.date)
    rows = db.execute(
        select(Transaction.type, Transaction.category_id, month_col, func.sum(Transaction.amount))
        .where(
            Transaction.user_id == user_id,
            Transaction.deleted_at.is_(None),
            Transaction.type.in_([TxType.INCOME, TxType.EXPENSE]),
            Transaction.date >= dt.date(year, 1, 1),
            Transaction.date <= dt.date(year, 12, 31),
        )
        .group_by(Transaction.type, Transaction.category_id, month_col)
    )
    cats = {c.id: c for c in category_svc.list_categories(db, user_id)}
    per_top: dict[str, dict[int, list[int]]] = {TxType.INCOME: {}, TxType.EXPENSE: {}}
    for tx_type, cat_id, month, total in rows:
        top = cats[cat_id].top
        per_top[tx_type].setdefault(top.id, [0] * 12)[int(month) - 1] += int(total)

    def to_rows(tx_type: str) -> list[YearRow]:
        tops = [c for c in cats.values() if c.parent_id is None and c.id in per_top[tx_type]]
        rows_ = [YearRow(c.name, per_top[tx_type][c.id], c.display_icon) for c in tops]
        return sorted(rows_, key=lambda r: -r.total)

    income_rows = to_rows(TxType.INCOME)
    div_months = [_stock_dividends(db, user_id, *month_range(year, m)) for m in range(1, 13)]
    if any(div_months):
        income_rows.append(YearRow("股票股利", div_months, "📈"))
        income_rows.sort(key=lambda r: -r.total)
    expense_rows = to_rows(TxType.EXPENSE)
    interest_months = [_pledge_interest(db, user_id, *month_range(year, m)) for m in range(1, 13)]
    if any(interest_months):
        expense_rows.append(YearRow("質押利息", interest_months, "🔒"))
        expense_rows.sort(key=lambda r: -r.total)
    petty_months = [_petty_cash(db, user_id, *month_range(year, m)) for m in range(1, 13)]
    if any(petty_months):
        expense_rows.append(YearRow(PETTY_LABEL, petty_months, "👛"))
        expense_rows.sort(key=lambda r: -r.total)
    for rows_, label, icon, lend in ((expense_rows, "貸款利息", "🏛️", False), (income_rows, "借出利息", "🤝", True)):
        months_ = [_loan_interest(db, user_id, *month_range(year, m), lend=lend) for m in range(1, 13)]
        if any(months_):
            rows_.append(YearRow(label, months_, icon))
            rows_.sort(key=lambda r: -r.total)
    income_total = YearRow("收入總計", [sum(r.months[i] for r in income_rows) for i in range(12)])
    expense_total = YearRow("支出總計", [sum(r.months[i] for r in expense_rows) for i in range(12)])
    net = YearRow("本期淨現金流", [income_total.months[i] - expense_total.months[i] for i in range(12)])
    return YearlyReport(year, income_rows, expense_rows, income_total, expense_total, net)


# ---------------------------------------------------------------- 資產負債表

# 現金不列入資產負債表：手上的現金只用來記花費（使用者決定），不算資產
ASSET_GROUPS = [
    (AccountType.BANK, "銀行存款"),
    (AccountType.STORED_VALUE, "電子支付／儲值"),
    (AccountType.PROPERTY, "不動產"),
    (AccountType.OTHER_ASSET, "其他資產"),
]
LIABILITY_GROUPS = [
    (AccountType.CREDIT_CARD, "信用卡"),
    (AccountType.LOAN, "貸款"),
]


@dataclass
class BalanceLine:
    label: str
    icon: str
    values: list[int | None]  # 每個月底；帳戶還沒開始記帳的月份為 None
    edit: str = ""  # 可以在資產負債表上調整時的查詢字串（account_id=… 或 stocks=1）


@dataclass
class BalanceGroup:
    label: str
    accounts: list[BalanceLine]
    subtotal: list[int]
    since: list[bool] | None = None  # 只列總額（沒有明細）的組：各月是否已經開始

    @property
    def started(self) -> list[bool]:
        """這一組在各月是否已經有帳戶開始記帳（還沒有的月份顯示「–」而不是 0）。"""
        if self.since is not None:
            return self.since
        return [any(l.values[i] is not None for l in self.accounts) for i in range(len(self.subtotal))]


@dataclass
class BalanceSheet:
    year: int
    months: list[int]  # 有哪些月份（今年只到本月）
    as_of: dt.date  # 最後一欄的日期
    assets: list[BalanceGroup]
    liabilities: list[BalanceGroup]
    total_assets: list[int]
    total_liabilities: list[int]
    net_worth: list[int]
    ends: list[dt.date] = field(default_factory=list)  # 每一欄的日期

    @property
    def growth(self) -> list[float | None]:
        """淨值月增減率（相對上個月）。"""
        out: list[float | None] = [None]
        for prev, cur in zip(self.net_worth, self.net_worth[1:]):
            out.append((cur - prev) / abs(prev) if prev else None)
        return out

    @property
    def has_data(self) -> list[bool]:
        """該月底是否已經有任何帳戶開始記帳（還沒開始的月份整欄顯示「–」）。"""
        lines = [l for g in self.assets + self.liabilities for l in g.accounts]
        return [any(l.values[i] is not None for l in lines) for i in range(len(self.months))]

    @property
    def debt_ratio(self) -> list[float | None]:
        return [l / a if a else None for a, l in zip(self.total_assets, self.total_liabilities)]


def balance_sheet(db: Session, user_id: int, year: int, today: dt.date | None = None) -> BalanceSheet:
    """各月底的資產負債表。負債以正數表示「欠多少」。"""
    today = today or dt.date.today()
    last_month = 12 if year < today.year else (today.month if year == today.year else 0)
    months = list(range(1, last_month + 1))
    ends = [min(month_range(year, m)[1], today) for m in months]
    snapshots = [account_svc.balances(db, user_id, d) for d in ends]
    accounts = account_svc.list_accounts(db, user_id)

    def started(acc, d) -> bool:
        return acc.opening_date is None or acc.opening_date <= d

    def build(groups, sign: int) -> list[BalanceGroup]:
        result = []
        for type_, label in groups:
            lines = []
            for acc in accounts:
                if acc.type != type_ or not acc.counts:
                    continue
                values = [
                    sign * snap.get(acc.id, 0) if started(acc, d) else None
                    for snap, d in zip(snapshots, ends)
                ]
                # 停用而且整年都是 0 的帳戶就不列
                if not acc.is_active and not any(values):
                    continue
                if all(v is None for v in values):
                    continue
                edit = f"account_id={acc.id}" if acc.type in tx_svc.RECONCILE_TYPES else ""
                lines.append(BalanceLine(acc.name, acc.icon, values, edit))
            if lines:
                subtotal = [sum(l.values[i] or 0 for l in lines) for i in range(len(months))]
                result.append(BalanceGroup(label, lines, subtotal))
        return result

    assets = build(ASSET_GROUPS, 1)
    # 外幣、股票放在現金、銀行、電子支付之後，不動產之前
    cash_like = {"現金", "銀行存款", "電子支付／儲值"}
    pos = sum(1 for g in assets if g.label in cash_like)
    for extra in (_fx_group(db, user_id, ends), _stock_group(db, user_id, ends)):
        if extra:
            assets.insert(pos, extra)
            pos += 1
    prop_group, lend_group, loan_group = _property_group(db, user_id, ends), *_loan_groups(db, user_id, ends)
    for extra in (prop_group, lend_group):
        if extra:
            _merge(assets, extra)
    liabilities = build(LIABILITY_GROUPS, -1)
    if loan_group:
        _merge(liabilities, loan_group)
    pledge_group = _pledge_group(db, user_id, ends)
    if pledge_group:
        liabilities.append(pledge_group)
    total_assets = [sum(g.subtotal[i] for g in assets) for i in range(len(months))]
    total_liabilities = [sum(g.subtotal[i] for g in liabilities) for i in range(len(months))]
    net_worth = [a - l for a, l in zip(total_assets, total_liabilities)]
    return BalanceSheet(
        year, months, ends[-1] if ends else dt.date(year, 12, 31),
        assets, liabilities, total_assets, total_liabilities, net_worth, ends,
    )



def _fx_group(db: Session, user_id: int, ends: list[dt.date]) -> BalanceGroup | None:
    """外幣部位在各月底的新台幣價值（依當時最新的匯率）。只列總額，不逐幣別列出。"""
    from app.services import fx

    trades = fx.list_trades(db, user_id)
    if not trades or not ends:
        return None
    subtotal = [sum(fx.value_at(db, user_id, d).values()) for d in ends]
    if not any(subtotal):
        return None
    first = min(t.date for t in trades)
    return BalanceGroup("外幣", [], subtotal, since=[d >= first for d in ends])



def _stock_group(db: Session, user_id: int, ends: list[dt.date]) -> BalanceGroup | None:
    """各月底每個交割戶的股票市值（依當時最新的股價）。"""
    from app.models import Account
    from app.services import stocks

    trades = stocks.list_trades(db, user_id)
    if not ends or not trades:
        return None
    first: dict[int, dt.date] = {}
    for t in trades:
        first.setdefault(t.account_id, t.date)
    snapshots = [stocks.value_by_account(db, user_id, d) for d in ends]
    accounts = {a.id: a for a in db.scalars(select(Account).where(Account.id.in_(first)))}
    lines = []
    for acc in sorted(accounts.values(), key=lambda a: (a.sort_order, a.id)):
        values = [snap.get(acc.id, 0) if d >= first[acc.id] else None for snap, d in zip(snapshots, ends)]
        if any(values):
            lines.append(BalanceLine(acc.name, "📈", values, "stocks=1"))
    if not lines:
        return None
    subtotal = [sum(l.values[i] or 0 for l in lines) for i in range(len(ends))]
    return BalanceGroup("股票", lines, subtotal)



class _DividendCategory:
    """月報表裡「股票股利」那一行用的假分類（只用來顯示）。"""

    id = None
    name = "股票股利"
    display_icon = "📈"
    parent_id = None


def _stock_dividends(db: Session, user_id: int, start: dt.date, end: dt.date) -> int:
    from app.models import StockKind
    from app.services import stocks

    return sum(
        t.amount for t in stocks.list_trades(db, user_id, end)
        if t.kind == StockKind.CASH_DIVIDEND and t.date >= start
    )



class _PledgeInterestCategory:
    id = None
    name = "質押利息"
    display_icon = "🔒"
    parent_id = None


def _pledge_interest(db: Session, user_id: int, start: dt.date, end: dt.date) -> int:
    from app.services import pledges

    return pledges.interest_between(db, user_id, start, end)


def _pledge_group(db: Session, user_id: int, ends: list[dt.date]) -> BalanceGroup | None:
    """股票質押的借款餘額（負債）。"""
    from app.services import pledges, stocks

    items = pledges.list_pledges(db, user_id)
    if not items or not ends:
        return None
    names = stocks.names(db, user_id)
    snapshots = [pledges.principal_at(db, user_id, d) for d in ends]
    lines = []
    for p in items:
        values = [snap.get(p.id) for snap in snapshots]
        if not any(values):
            continue
        label = f"{p.symbol} {names.get(p.symbol, '')} 質押".replace("  ", " ")
        lines.append(BalanceLine(label, "🔒", values))
    if not lines:
        return None
    subtotal = [sum(l.values[i] or 0 for l in lines) for i in range(len(ends))]
    return BalanceGroup("股票質押", lines, subtotal)



class _Pseudo:
    """報表裡不是一般分類的那幾行（貸款利息等）用的假分類（只用來顯示）。"""

    id = None
    parent_id = None

    def __init__(self, name: str, icon: str):
        self.name, self.display_icon = name, icon


def _loan_interest(db: Session, user_id: int, start: dt.date, end: dt.date, lend=False) -> int:
    from app.services import loans

    return loans.interest_between(db, user_id, start, end, lend=lend)


def _merge(groups: list[BalanceGroup], extra: BalanceGroup) -> None:
    """同名的組別合併（例如舊的「不動產」帳戶和不動產模組），沒有就加在最後。"""
    for g in groups:
        if g.label == extra.label:
            g.accounts.extend(extra.accounts)
            g.subtotal = [a + b for a, b in zip(g.subtotal, extra.subtotal)]
            return
    groups.append(extra)


def _group(label: str, lines: list[BalanceLine], n: int) -> BalanceGroup | None:
    if not lines:
        return None
    return BalanceGroup(label, lines, [sum(l.values[i] or 0 for l in lines) for i in range(n)])


def _property_group(db: Session, user_id: int, ends: list[dt.date]) -> BalanceGroup | None:
    from app.services import properties

    if not ends:
        return None
    lines = []
    for p in properties.list_properties(db, user_id):
        values = [properties.value_at(p, d)[0] for d in ends]
        if any(v is not None for v in values):
            st = properties.state_of(db, p, ends[-1])
            lines.append(BalanceLine(p.name, st.icon, values))
    return _group("不動產", lines, len(ends))


def _loan_groups(db: Session, user_id: int, ends: list[dt.date]):
    """（借出款項：資產, 貸款：負債）"""
    from app.services import loans

    if not ends:
        return None, None
    snapshots = [loans.balance_at(db, user_id, d) for d in ends]
    lend, borrow = [], []
    for loan in loans.list_loans(db, user_id):
        values = [snap.get(loan.id) for snap in snapshots]
        if not any(values):
            continue
        label = loan.name if loan.is_lend or loan.kind_label in loan.name else f"{loan.name}（{loan.kind_label}）"
        line = BalanceLine(label, loan.icon, values)
        (lend if loan.is_lend else borrow).append(line)
    return _group("借出款項", lend, len(ends)), _group("貸款", borrow, len(ends))


# ---------------------------------------------------------------- 財務與投資活動

# 「帳戶現金」：可以直接動用的錢（信用卡欠款是負數）
CASH_TYPES = {AccountType.CASH, AccountType.BANK, AccountType.STORED_VALUE, AccountType.CREDIT_CARD}


@dataclass
class ActivityLine:
    label: str
    icon: str
    amount: int  # 正數：流入帳戶；負數：流出
    href: str = ""


@dataclass
class CashFlow:
    """不算收支、但確實讓帳戶現金進出的項目（還本金、買賣股票、換匯、買房…）。

    收支淨額 + 活動合計 = 帳戶現金實際增減（和帳戶餘額的變化一致）。
    """

    lines: list[ActivityLine]
    cash_change: int

    @property
    def total(self) -> int:
        return sum(l.amount for l in self.lines)


def _cash_ids(db: Session, user_id: int) -> set[int]:
    return {a.id for a in account_svc.list_accounts(db, user_id) if a.type in CASH_TYPES and a.counts}


def _cash_total(db: Session, user_id: int, as_of: dt.date, cash: set[int]) -> int:
    return sum(v for k, v in account_svc.balances(db, user_id, as_of).items() if k in cash)


def activities(db: Session, user_id: int, start: dt.date, end: dt.date, net: int) -> CashFlow:
    """net：同期間的收支淨額。最後一行「其他」是剩下的差額（轉到非現金帳戶、餘額調整、
    沒指定帳戶的利息等），確保合計一定和帳戶現金的變化對得上。"""
    from app.models import PledgeEventKind, StockKind
    from app.services import fx, loans, pledges, properties, stocks

    cash = _cash_ids(db, user_id)
    inside = lambda d: start <= d <= end  # noqa: E731
    sums: dict[str, int] = {}

    def add(key: str, account_id: int | None, amount: int) -> None:
        if account_id in cash:
            sums[key] = sums.get(key, 0) + amount

    for t in stocks.list_trades(db, user_id, end):
        if inside(t.date) and t.kind in (StockKind.BUY, StockKind.SELL) and not t.settles_in_fx:
            add("stock", t.account_id, -t.amount if t.kind == StockKind.BUY else t.amount)
    for t in fx.list_trades(db, user_id, end, with_stocks=False):
        if inside(t.date) and t.account_id:
            if t.from_currency == fx.TWD:
                add("fx", t.account_id, -((t.from_amount or 0) // 100))
            if t.to_currency == fx.TWD:
                add("fx", t.account_id, t.to_amount // 100)
    from app.services import stock_rebates

    for r in stock_rebates.list_all(db, user_id, managed=None):
        if inside(r.date):
            add("rebate", r.account_id, r.amount)
    for p in pledges.list_pledges(db, user_id):
        if inside(p.date):
            add("pledge", p.loan_account_id, p.principal)
        for e in p.events:
            if inside(e.date) and e.kind != PledgeEventKind.INTEREST:
                add("pledge", e.account_id, -e.amount)
    for loan in loans.list_loans(db, user_id):
        key, sign = ("lend", -1) if loan.is_lend else ("loan", 1)
        if inside(loan.date):
            add(key, loan.account_id, sign * loan.principal)
        for pay in loan.payments:
            if inside(pay.date):
                add(key, pay.account_id, -sign * pay.principal)
    for p in properties.list_properties(db, user_id):
        if inside(p.date):
            add("property", p.pay_account_id, -(p.price + p.costs))
        if p.sold_date and inside(p.sold_date):
            add("property", p.sale_account_id, (p.sale_price or 0) - p.sale_costs)

    labels = {
        "loan": ("貸款：借入／還本金", "🏛️", "/loans"),
        "pledge": ("股票質押：借入／還款", "🔒", "/stocks#pledges"),
        "stock": ("股票：買進／賣出", "📈", "/stocks"),
        "rebate": ("股票：手續費折讓", "🎟️", "/stocks/rebates"),
        "fx": ("換匯", "💱", "/fx"),
        "property": ("不動產：購入／出售", "🏠", "/properties"),
        "lend": ("借給別人：借出／收回", "🤝", "/loans"),
    }
    lines = [ActivityLine(*labels[k][:2], sums[k], labels[k][2]) for k in labels if sums.get(k)]
    opening = sum(a.opening_balance for a in account_svc.list_accounts(db, user_id)
                  if a.id in cash and a.opening_date and inside(a.opening_date))
    if opening:
        lines.append(ActivityLine("帳戶開始記帳時的期初餘額", "🏁", opening, "/accounts"))
    change = _cash_total(db, user_id, end, cash) - _cash_total(db, user_id, start - dt.timedelta(days=1), cash)
    other = change - net - sum(l.amount for l in lines)
    if other:
        lines.append(ActivityLine("其他（轉到非現金帳戶、餘額調整等）", "🔁", other))
    return CashFlow(lines, change)


@dataclass
class YearActivities:
    rows: list[YearRow]
    total: YearRow
    cash_change: YearRow


def year_activities(db: Session, user_id: int, report: YearlyReport) -> YearActivities:
    per_month = [activities(db, user_id, *month_range(report.year, m), report.net.months[m - 1])
                 for m in range(1, 13)]
    rows: dict[str, YearRow] = {}
    for i, cf in enumerate(per_month):
        for line in cf.lines:
            rows.setdefault(line.label, YearRow(line.label, [0] * 12, line.icon)).months[i] += line.amount
    order = [r for r in rows.values() if not r.label.startswith("其他")] + \
            [r for r in rows.values() if r.label.startswith("其他")]
    total = YearRow("活動合計", [cf.total for cf in per_month])
    change = YearRow("帳戶現金實際增減", [cf.cash_change for cf in per_month])
    return YearActivities(order, total, change)
