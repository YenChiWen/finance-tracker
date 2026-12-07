"""貸款：房貸、信貸、個人借貸（我借別人的錢，或借給別人）。

- 撥款：借入時錢進到 account（餘額增加）、借款餘額列為負債；借出時從 account 付出、列為資產
- 繳款：本金讓借款餘額減少（還債，不算支出）；利息與手續費算支出（借出時收到的利息算收入）
- 開始記帳前就有的貸款：account 留空（不影響帳戶餘額），用 paid_before 填已經還掉的本金
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AccountType, Loan, LoanKind, LoanMethod, LoanPayment
from app.services import accounts as account_svc
from app.services.common import ServiceError

MONEY_TYPES = {AccountType.CASH, AccountType.BANK, AccountType.STORED_VALUE}


def money_accounts(db: Session, user_id: int, *keep_ids) -> list:
    """可以撥款、繳款的帳戶：現金、銀行、電子支付（停用的帳戶只在已經用到時列出）。"""
    return [
        a for a in account_svc.list_accounts(db, user_id)
        if a.type in MONEY_TYPES and (a.is_active or a.id in keep_ids)
    ]


def _round(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def rate_of(loan: Loan) -> Decimal:
    try:
        return Decimal(loan.rate or "0")
    except InvalidOperation:
        return Decimal(0)


def months_between(start: dt.date, end: dt.date) -> int:
    """start 之後過了幾個完整的月（每月同一天算一期）。"""
    n = (end.year - start.year) * 12 + end.month - start.month
    if end.day < start.day:
        n -= 1
    return max(n, 0)


def add_months(d: dt.date, n: int, day: int | None = None) -> dt.date:
    index = d.year * 12 + d.month - 1 + n
    y, m = divmod(index, 12)
    m += 1
    day = day or d.day
    last = (dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m, min(day, last))


# ---------------------------------------------------------------- 狀態


@dataclass
class ScheduleRow:
    no: int  # 第幾期（從撥款起算）
    date: dt.date
    principal: int
    interest: int
    balance: int  # 這期繳完後的餘額

    @property
    def total(self) -> int:
        return self.principal + self.interest


@dataclass
class LoanState:
    loan: Loan
    balance: int  # 借款餘額（還欠多少／對方還欠多少）
    principal_paid: int  # 記帳後還的本金
    interest_paid: int
    fee_paid: int
    payments: int  # 繳了幾次
    last_date: dt.date | None
    as_of: dt.date

    @property
    def is_closed(self) -> bool:
        return self.balance <= 0

    @property
    def rate(self) -> Decimal:
        return rate_of(self.loan)

    @property
    def monthly_rate(self) -> Decimal:
        return self.rate / 1200

    @property
    def progress(self) -> float:
        """已還比例（0–1）。"""
        return 1 - self.balance / self.loan.principal if self.loan.principal else 1

    @property
    def elapsed(self) -> int:
        return months_between(self.loan.date, self.as_of)

    @property
    def remaining_months(self) -> int | None:
        if not self.loan.term_months:
            return None
        return max(self.loan.term_months - self.elapsed, 0)

    @property
    def in_grace(self) -> bool:
        return bool(self.loan.grace_months) and self.elapsed < self.loan.grace_months

    @property
    def end_date(self) -> dt.date | None:
        return add_months(self.loan.date, self.loan.term_months) if self.loan.term_months else None

    def next_split(self) -> tuple[int | None, int]:
        """下一期建議的（本金, 利息）；本金是 None 表示沒有固定的還款方式。"""
        interest = _round(Decimal(self.balance) * self.monthly_rate)
        if self.is_closed:
            return 0, 0
        method = self.loan.method
        if self.in_grace:
            return 0, interest
        n = self.remaining_months
        if method == LoanMethod.FREE or not n:
            return None, interest
        if method == LoanMethod.PRINCIPAL:
            return min(_round(Decimal(self.balance) / n), self.balance), interest
        r = self.monthly_rate
        if r == 0:
            payment = Decimal(self.balance) / n
        else:
            payment = Decimal(self.balance) * r / (1 - (1 + r) ** -n)
        return min(max(_round(payment) - interest, 0), self.balance), interest

    @property
    def next_payment(self) -> int | None:
        p, i = self.next_split()
        return None if p is None else p + i

    @property
    def next_due(self) -> dt.date | None:
        if self.is_closed:
            return None
        day = self.loan.pay_day or self.loan.date.day
        d = add_months(self.as_of.replace(day=1), 0, day)
        if d < self.as_of:
            d = add_months(self.as_of.replace(day=1), 1, day)
        if self.last_date and self.last_date.year == d.year and self.last_date.month == d.month:
            return add_months(d.replace(day=1), 1, day)
        return d

    def schedule(self, limit: int = 600) -> list[ScheduleRow]:
        """依目前的餘額、利率、剩下的期數，試算之後每一期（固定利率的估算）。"""
        if self.is_closed or not self.loan.term_months or self.loan.method == LoanMethod.FREE:
            return []
        rows: list[ScheduleRow] = []
        balance = Decimal(self.balance)
        r = self.monthly_rate
        term, grace = self.loan.term_months, self.loan.grace_months or 0
        day = self.loan.pay_day or self.loan.date.day
        start_no = self.elapsed + 1
        payment = None
        for no in range(start_no, term + 1):
            if balance <= 0 or len(rows) >= limit:
                break
            interest = balance * r
            if no <= grace:
                principal = Decimal(0)
            else:
                n = term - no + 1
                if self.loan.method == LoanMethod.PRINCIPAL:
                    principal = balance / n
                else:
                    if payment is None:
                        payment = balance / n if r == 0 else balance * r / (1 - (1 + r) ** -n)
                    principal = payment - interest
                if no == term:
                    principal = balance
            principal = min(principal, balance)
            balance -= principal
            rows.append(ScheduleRow(no, add_months(self.loan.date, no, day), _round(principal),
                                    _round(interest), _round(balance)))
        return rows

    @property
    def remaining_interest(self) -> int:
        return sum(r.interest for r in self.schedule())


def state_of(loan: Loan, as_of: dt.date | None = None) -> LoanState:
    as_of = as_of or dt.date.today()
    pp = ip = fp = n = 0
    last = None
    for p in loan.payments:
        if p.date > as_of:
            continue
        pp, ip, fp, n = pp + p.principal, ip + p.interest, fp + p.fee, n + 1
        last = p.date
    return LoanState(loan, loan.principal - loan.paid_before - pp, pp, ip, fp, n, last, as_of)


def list_loans(db: Session, user_id: int) -> list[Loan]:
    return list(db.scalars(
        select(Loan).where(Loan.user_id == user_id).order_by(Loan.date, Loan.id)
    ).unique())


def states(db: Session, user_id: int, as_of: dt.date | None = None) -> list[LoanState]:
    return [state_of(l, as_of) for l in list_loans(db, user_id) if as_of is None or l.date <= as_of]


@dataclass
class Overview:
    borrow: list[LoanState]
    lend: list[LoanState]
    closed: list[LoanState]
    year_interest: int  # 今年付的利息與費用
    year_principal: int  # 今年還的本金

    @property
    def debt(self) -> int:
        return sum(s.balance for s in self.borrow)

    @property
    def receivable(self) -> int:
        return sum(s.balance for s in self.lend)

    @property
    def monthly(self) -> int:
        return sum(s.next_payment or 0 for s in self.borrow)


def overview(db: Session, user_id: int, today: dt.date | None = None) -> Overview:
    today = today or dt.date.today()
    sts = states(db, user_id, today)
    year_start = dt.date(today.year, 1, 1)
    yi = yp = 0
    for s in sts:
        if s.loan.is_lend:
            continue
        for p in s.loan.payments:
            if year_start <= p.date <= today:
                yi += p.interest + p.fee
                yp += p.principal
    open_ = [s for s in sts if not s.is_closed]
    return Overview(
        borrow=[s for s in open_ if not s.loan.is_lend],
        lend=[s for s in open_ if s.loan.is_lend],
        closed=[s for s in sts if s.is_closed],
        year_interest=yi, year_principal=yp,
    )


# ---------------------------------------------------------------- 新增、修改、刪除


def _int(value, label: str, allow_zero=False, blank=None):
    text = str(value if value is not None else "").replace(",", "").strip()
    if text == "":
        if blank is not None:
            return blank
        raise ServiceError(f"請輸入{label}")
    try:
        n = int(text)
    except ValueError as exc:
        raise ServiceError(f"{label}必須是整數") from exc
    if n < 0 or (n == 0 and not allow_zero):
        raise ServiceError(f"{label}必須大於 0")
    return n


def _rate(value) -> str:
    text = str(value or "").replace("%", "").strip()
    if not text:
        return ""
    try:
        if Decimal(text) < 0:
            raise ServiceError("利率不能是負數")
    except InvalidOperation as exc:
        raise ServiceError("利率格式不正確") from exc
    return text


def _account(db: Session, user_id: int, account_id, label: str):
    if account_id in (None, ""):
        return None
    acc = account_svc.get(db, user_id, int(account_id))
    if acc.type not in MONEY_TYPES:
        raise ServiceError(f"{label}必須是現金、銀行或電子支付帳戶")
    return acc.id


def _apply(db: Session, user_id: int, loan: Loan, f: dict) -> None:
    try:
        loan.kind = LoanKind(f.get("kind") or LoanKind.CREDIT).value
        loan.method = LoanMethod(f.get("method") or LoanMethod.ANNUITY).value
    except ValueError as exc:
        raise ServiceError("貸款種類或還款方式不正確") from exc
    loan.direction = "lend" if f.get("direction") == "lend" else "borrow"
    if loan.direction == "lend" and loan.kind != LoanKind.PERSONAL:
        loan.kind = LoanKind.PERSONAL.value
    name = (f.get("name") or "").strip()
    if not name:
        raise ServiceError("請輸入名稱")
    loan.name = name
    loan.counterparty = (f.get("counterparty") or "").strip()
    if f.get("date") is None:
        raise ServiceError("請選擇撥款日期")
    loan.date = f["date"]
    loan.principal = _int(f.get("principal"), "借款金額")
    loan.paid_before = _int(f.get("paid_before"), "已還本金", allow_zero=True, blank=0)
    if loan.paid_before > loan.principal:
        raise ServiceError("開始記帳前已還的本金不能超過借款金額")
    loan.rate = _rate(f.get("rate"))
    loan.term_months = _int(f.get("term_months"), "期數", blank=None) if str(f.get("term_months") or "").strip() else None
    loan.grace_months = _int(f.get("grace_months"), "寬限期", allow_zero=True, blank=0)
    if loan.term_months and loan.grace_months >= loan.term_months:
        raise ServiceError("寬限期必須比總期數短")
    pay_day = str(f.get("pay_day") or "").strip()
    loan.pay_day = _int(pay_day, "繳款日") if pay_day else None
    if loan.pay_day and not 1 <= loan.pay_day <= 31:
        raise ServiceError("繳款日必須在 1 到 31 之間")
    loan.account_id = _account(db, user_id, f.get("account_id"), "撥款帳戶")
    loan.pay_account_id = _account(db, user_id, f.get("pay_account_id"), "繳款帳戶")
    prop_id = f.get("property_id")
    if prop_id not in (None, ""):
        from app.services import properties

        properties.get(db, user_id, int(prop_id))
        loan.property_id = int(prop_id)
    else:
        loan.property_id = None
    loan.note = (f.get("note") or "").strip()


def check(loan: Loan) -> None:
    paid = loan.paid_before
    for p in sorted(loan.payments, key=lambda p: (p.date, p.id or 0)):
        if p.date < loan.date:
            raise ServiceError("繳款日期不能早於撥款日期")
        paid += p.principal
        if paid > loan.principal:
            raise ServiceError(f"{p.date:%Y/%m/%d} 累計還的本金超過借款金額")


def create(db: Session, user_id: int, **fields) -> Loan:
    loan = Loan(user_id=user_id)
    _apply(db, user_id, loan, fields)
    db.add(loan)
    db.commit()
    return loan


def get(db: Session, user_id: int, loan_id: int) -> Loan:
    loan = db.get(Loan, loan_id)
    if loan is None or loan.user_id != user_id:
        raise ServiceError("找不到這筆貸款")
    return loan


def update(db: Session, user_id: int, loan_id: int, **fields) -> Loan:
    loan = get(db, user_id, loan_id)
    try:
        _apply(db, user_id, loan, fields)
        check(loan)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return loan


def delete(db: Session, user_id: int, loan_id: int) -> None:
    db.delete(get(db, user_id, loan_id))
    db.commit()


def add_payment(db: Session, user_id: int, loan_id: int, *, date, principal="", interest="", fee="",
                account_id=None, note="") -> LoanPayment:
    loan = get(db, user_id, loan_id)
    if date is None:
        raise ServiceError("請選擇日期")
    pay = LoanPayment(
        user_id=user_id, date=date,
        principal=_int(principal, "本金", allow_zero=True, blank=0),
        interest=_int(interest, "利息", allow_zero=True, blank=0),
        fee=_int(fee, "手續費", allow_zero=True, blank=0),
        account_id=_account(db, user_id, account_id, "帳戶"),
        note=(note or "").strip(),
    )
    if pay.total == 0:
        raise ServiceError("請輸入本金或利息")
    loan.payments.append(pay)
    try:
        check(loan)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return pay


def delete_payment(db: Session, user_id: int, payment_id: int) -> Loan:
    pay = db.get(LoanPayment, payment_id)
    if pay is None or pay.user_id != user_id:
        raise ServiceError("找不到這筆紀錄")
    loan = pay.loan
    loan.payments.remove(pay)
    db.commit()
    return loan


# ---------------------------------------------------------------- 給帳戶、報表用


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """撥款與繳款對帳戶餘額的影響（借入：撥款 +、繳款 −；借出相反）。"""
    result: dict[int, int] = defaultdict(int)
    for loan in list_loans(db, user_id):
        sign = -1 if loan.is_lend else 1
        if loan.account_id and (as_of is None or loan.date <= as_of):
            result[loan.account_id] += sign * loan.principal
        for p in loan.payments:
            if p.account_id and (as_of is None or p.date <= as_of):
                result[p.account_id] -= sign * p.total
    return dict(result)


def interest_between(db: Session, user_id: int, start: dt.date, end: dt.date, lend=False) -> int:
    """這段期間付的利息與手續費（lend=True：收到的利息）。"""
    return sum(
        p.interest + p.fee for loan in list_loans(db, user_id) if loan.is_lend == lend
        for p in loan.payments if start <= p.date <= end
    )


def balance_at(db: Session, user_id: int, as_of: dt.date) -> dict[int, int]:
    return {l.id: state_of(l, as_of).balance for l in list_loans(db, user_id) if l.date <= as_of}


def count_for_account(db: Session, user_id: int, account_id: int) -> int:
    n = 0
    for loan in list_loans(db, user_id):
        n += account_id in (loan.account_id, loan.pay_account_id)
        n += sum(1 for p in loan.payments if p.account_id == account_id)
    return n
