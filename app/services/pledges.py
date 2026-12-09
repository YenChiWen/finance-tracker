"""股票質押：用持股當擔保借錢。

- 建立質押：借款撥入銀行帳戶（餘額增加），借款餘額列為負債
- 還款：從銀行帳戶付出、借款餘額減少（不算支出，是還債）
- 付息：從銀行帳戶付出，算「質押利息」支出
- 增加／解除擔保：改變質押中的股數
- 質押中的股數仍然是你的持股（算市值、領股利），但不能賣；要賣先解除擔保
- 維持率 = 擔保股票市值 ÷ 借款餘額 × 100%；低於 130% 通常會被追繳
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AccountType, PledgeEventKind, StockPledge, StockPledgeEvent
from app.services import accounts as account_svc
from app.services import stocks
from app.services.common import ServiceError

WARN_RATIO = Decimal(166)
CALL_RATIO = Decimal(130)


# ---------------------------------------------------------------- 狀態


@dataclass
class PledgeState:
    pledge: StockPledge
    shares: int  # 目前質押中的股數
    principal: int  # 借款餘額
    interest_paid: int
    last_interest_date: dt.date
    price: Decimal | None
    price_date: dt.date | None
    as_of: dt.date

    @property
    def is_closed(self) -> bool:
        return self.principal == 0 and self.shares == 0

    @property
    def collateral_value(self) -> Decimal | None:
        return self.price * self.shares if self.price is not None else None

    @property
    def ratio(self) -> Decimal | None:
        """維持率（%）。"""
        if not self.principal or self.collateral_value is None:
            return None
        return self.collateral_value / self.principal * 100

    @property
    def level(self) -> str:
        r = self.ratio
        if r is None:
            return ""
        return "danger" if r < CALL_RATIO else "warn" if r < WARN_RATIO else "ok"

    @property
    def accrued_interest(self) -> int:
        """從上次付息到今天，估計累積的利息（借款餘額 × 年利率 × 天數 / 365）。"""
        rate = rate_of(self.pledge)
        if not rate or not self.principal:
            return 0
        days = max((self.as_of - self.last_interest_date).days, 0)
        return int(Decimal(self.principal) * rate / 100 * days / 365)


def rate_of(pledge: StockPledge) -> Decimal:
    try:
        return Decimal(pledge.rate or "0")
    except InvalidOperation:
        return Decimal(0)


def state_of(pledge: StockPledge, as_of: dt.date | None = None, price=None) -> PledgeState:
    as_of = as_of or dt.date.today()
    shares, principal, interest, last_interest = pledge.shares, pledge.principal, 0, pledge.date
    for e in pledge.events:
        if e.date > as_of:
            continue
        if e.kind == PledgeEventKind.REPAY:
            principal -= e.amount
        elif e.kind == PledgeEventKind.INTEREST:
            interest += e.amount
            last_interest = max(last_interest, e.date)
        elif e.kind == PledgeEventKind.ADD:
            shares += e.shares
        elif e.kind == PledgeEventKind.RELEASE:
            shares -= e.shares
    p, pd = price if price else (None, None)
    return PledgeState(pledge, shares, principal, interest, last_interest, p, pd, as_of)


def list_pledges(db: Session, user_id: int) -> list[StockPledge]:
    return list(
        db.scalars(
            select(StockPledge).where(StockPledge.user_id == user_id).order_by(StockPledge.date, StockPledge.id)
        ).unique()
    )


def states(db: Session, user_id: int, as_of: dt.date | None = None, include_closed=False) -> list[PledgeState]:
    result = []
    for p in list_pledges(db, user_id):
        if as_of and p.date > as_of:
            continue
        st = state_of(p, as_of, stocks.latest_price(db, user_id, p.symbol, as_of))
        if include_closed or not st.is_closed:
            result.append(st)
    return result


@dataclass
class Summary:
    states: list[PledgeState]

    @property
    def principal(self) -> int:
        return sum(s.principal for s in self.states)

    @property
    def collateral_value(self) -> Decimal:
        return sum((s.collateral_value or 0 for s in self.states), Decimal(0))

    @property
    def ratio(self) -> Decimal | None:
        return self.collateral_value / self.principal * 100 if self.principal else None

    @property
    def level(self) -> str:
        r = self.ratio
        if r is None:
            return ""
        return "danger" if r < CALL_RATIO else "warn" if r < WARN_RATIO else "ok"

    @property
    def accrued_interest(self) -> int:
        return sum(s.accrued_interest for s in self.states)


def summary(db: Session, user_id: int) -> Summary:
    return Summary(states(db, user_id))


@dataclass
class AccountSummary(Summary):
    """一個證券戶（交割帳戶）的整戶狀況。券商看的是整戶維持率：
    這個戶頭所有擔保品市值 ÷ 所有質押借款，不是單筆質押各自算。"""

    account: object = None


def by_account(items: list[PledgeState]) -> list[AccountSummary]:
    """把質押依交割帳戶分組（沿用傳進來的順序）。"""
    groups: dict[int, AccountSummary] = {}
    for st in items:
        g = groups.get(st.pledge.account_id)
        if g is None:
            g = groups[st.pledge.account_id] = AccountSummary([], st.pledge.account)
        g.states.append(st)
    return list(groups.values())


def account_summary(db: Session, user_id: int, account_id: int) -> AccountSummary:
    """某個證券戶目前（未結清）的整戶狀況。"""
    acc = account_svc.get(db, user_id, account_id)
    return AccountSummary([st for st in states(db, user_id) if st.pledge.account_id == account_id], acc)


def pledged_shares(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[tuple[int, str], int]:
    """各（交割帳戶, 股票）目前質押中的股數。"""
    result: dict[tuple[int, str], int] = defaultdict(int)
    for p in list_pledges(db, user_id):
        if as_of and p.date > as_of:
            continue
        result[(p.account_id, p.symbol)] += state_of(p, as_of).shares
    return dict(result)


# ---------------------------------------------------------------- 一致性檢查


def check_consistency(db: Session, user_id: int) -> None:
    """任何時間點：質押股數不能超過持股、借款餘額不能是負的、解除擔保不能超過質押中的股數。

    股票紀錄或質押紀錄有變動時都要呼叫（賣股票時，質押中的股數不能賣）。
    """
    db.flush()
    pledges = list_pledges(db, user_id)
    if not pledges:
        return
    trades = stocks.list_trades(db, user_id)
    dates = sorted({t.date for t in trades} | {p.date for p in pledges} | {e.date for p in pledges for e in p.events})
    names = stocks.names(db, user_id)
    # 交易照日期只跑一遍：每到一天，就把那天（含）以前的交易套用進持股，再檢查那一天
    book, i = stocks.Book(), 0
    for d in dates:
        while i < len(trades) and trades[i].date <= d:
            book.apply(trades[i])
            i += 1
        locked: dict[tuple[int, str], int] = defaultdict(int)
        for p in pledges:
            if p.date > d:
                continue
            st = state_of(p, d)
            if st.principal < 0:
                raise ServiceError(f"{d:%Y/%m/%d} 還款金額超過「{p.symbol} 質押」的借款餘額")
            if st.shares < 0:
                raise ServiceError(f"{d:%Y/%m/%d} 解除擔保的股數超過「{p.symbol} 質押」中的股數")
            locked[(p.account_id, p.symbol)] += st.shares
        for (account_id, symbol), n in locked.items():
            held = book.get(account_id, symbol).shares
            if n > held:
                label = f"{symbol} {names.get(symbol, '')}".strip()
                raise ServiceError(
                    f"{d:%Y/%m/%d} {label} 只有 {held:,} 股，其中 {n:,} 股質押中；"
                    "質押中的股數不能賣，要賣請先解除擔保"
                )


# ---------------------------------------------------------------- 新增、修改、刪除


def _int(value, label: str, positive=True) -> int:
    text = str(value if value is not None else "").replace(",", "").strip()
    try:
        n = int(text)
    except ValueError as exc:
        raise ServiceError(f"請輸入{label}（整數）") from exc
    if n < 0 or (positive and n == 0):
        raise ServiceError(f"{label}必須大於 0")
    return n


def _bank(db: Session, user_id: int, account_id: int | None, label: str):
    if account_id is None:
        raise ServiceError(f"請選擇{label}")
    acc = account_svc.get(db, user_id, account_id)
    if acc.type != AccountType.BANK:
        raise ServiceError(f"{label}必須是銀行帳戶")
    return acc


def create(db: Session, user_id: int, *, date, account_id, symbol, shares, principal, loan_account_id,
           rate="", lender="", note="") -> StockPledge:
    if date is None:
        raise ServiceError("請選擇日期")
    symbol = (symbol or "").strip().upper()
    if not symbol or account_id is None:
        raise ServiceError("請選擇要質押的股票")
    account_svc.get(db, user_id, account_id)
    _bank(db, user_id, loan_account_id, "借款撥入的帳戶")
    rate_text = str(rate or "").replace("%", "").strip()
    if rate_text:
        try:
            if Decimal(rate_text) < 0:
                raise ServiceError("利率不能是負數")
        except InvalidOperation as exc:
            raise ServiceError("利率格式不正確") from exc
    pledge = StockPledge(
        user_id=user_id, date=date, account_id=account_id, symbol=symbol, shares=_int(shares, "質押股數"),
        principal=_int(principal, "借款金額"), loan_account_id=loan_account_id, rate=rate_text,
        lender=(lender or "").strip(), note=(note or "").strip(),
    )
    db.add(pledge)
    try:
        check_consistency(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return pledge


def get(db: Session, user_id: int, pledge_id: int) -> StockPledge:
    pledge = db.get(StockPledge, pledge_id)
    if pledge is None or pledge.user_id != user_id:
        raise ServiceError("找不到這筆質押")
    return pledge


def update(db: Session, user_id: int, pledge_id: int, *, rate="", lender="", note="") -> StockPledge:
    """只開放修改利率、借款對象、備註；股數與金額請用事件調整。"""
    pledge = get(db, user_id, pledge_id)
    rate_text = str(rate or "").replace("%", "").strip()
    try:
        if rate_text and Decimal(rate_text) < 0:
            raise ServiceError("利率不能是負數")
    except InvalidOperation as exc:
        raise ServiceError("利率格式不正確") from exc
    pledge.rate, pledge.lender, pledge.note = rate_text, (lender or "").strip(), (note or "").strip()
    db.commit()
    return pledge


def delete(db: Session, user_id: int, pledge_id: int) -> None:
    db.delete(get(db, user_id, pledge_id))
    db.commit()


def add_event(db: Session, user_id: int, pledge_id: int, *, kind, date, amount="", shares="",
              account_id=None, note="") -> StockPledgeEvent:
    pledge = get(db, user_id, pledge_id)
    if date is None:
        raise ServiceError("請選擇日期")
    if date < pledge.date:
        raise ServiceError("日期不能早於質押開始的日期")
    try:
        kind = PledgeEventKind(kind)
    except ValueError as exc:
        raise ServiceError("種類不正確") from exc
    event = StockPledgeEvent(pledge_id=pledge.id, user_id=user_id, date=date, kind=kind.value,
                             note=(note or "").strip())
    if kind in (PledgeEventKind.REPAY, PledgeEventKind.INTEREST):
        event.amount = _int(amount, "金額")
        event.account_id = _bank(db, user_id, account_id, "付款帳戶").id
    else:
        event.shares = _int(shares, "股數")
    pledge.events.append(event)
    try:
        check_consistency(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return event


def close_out(db: Session, user_id: int, pledge_id: int, *, date, account_id=None, interest="",
              note="") -> StockPledge:
    """一鍵解除質押：還清剩下的借款（可順便付最後一期利息），並解除全部擔保股數。"""
    pledge = get(db, user_id, pledge_id)
    if date is None:
        raise ServiceError("請選擇日期")
    if date < pledge.date:
        raise ServiceError("日期不能早於質押開始的日期")
    st = state_of(pledge, date)
    if st.principal == 0 and st.shares == 0:
        raise ServiceError("這筆質押已經結清了")
    note = (note or "").strip()
    has_interest = str(interest or "").strip() not in ("", "0")
    if st.principal or has_interest:
        acc = _bank(db, user_id, account_id, "付款帳戶")
    if has_interest:
        pledge.events.append(StockPledgeEvent(user_id=user_id, date=date, kind=PledgeEventKind.INTEREST.value,
                                              amount=_int(interest, "利息"), account_id=acc.id, note=note))
    if st.principal:
        pledge.events.append(StockPledgeEvent(user_id=user_id, date=date, kind=PledgeEventKind.REPAY.value,
                                              amount=st.principal, account_id=acc.id, note=note))
    if st.shares:
        pledge.events.append(StockPledgeEvent(user_id=user_id, date=date, kind=PledgeEventKind.RELEASE.value,
                                              shares=st.shares, note=note))
    try:
        check_consistency(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return pledge


def delete_event(db: Session, user_id: int, event_id: int) -> StockPledge:
    event = db.get(StockPledgeEvent, event_id)
    if event is None or event.user_id != user_id:
        raise ServiceError("找不到這筆紀錄")
    pledge = event.pledge
    pledge.events.remove(event)
    try:
        check_consistency(db, user_id)
    except ServiceError as exc:
        db.rollback()
        raise ServiceError(f"刪掉這筆之後會不一致：{exc}") from exc
    db.commit()
    return pledge


# ---------------------------------------------------------------- 給帳戶、報表用


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """借款撥入（+）、還款與付息（−）對銀行帳戶的影響。"""
    result: dict[int, int] = defaultdict(int)
    for p in list_pledges(db, user_id):
        if as_of is None or p.date <= as_of:
            result[p.loan_account_id] += p.principal
        for e in p.events:
            if e.account_id and (as_of is None or e.date <= as_of):
                result[e.account_id] -= e.amount
    return dict(result)


def interest_between(db: Session, user_id: int, start: dt.date, end: dt.date) -> int:
    return sum(
        e.amount for p in list_pledges(db, user_id) for e in p.events
        if e.kind == PledgeEventKind.INTEREST and start <= e.date <= end
    )


def principal_at(db: Session, user_id: int, as_of: dt.date) -> dict[int, int]:
    """各質押在某天的借款餘額（給資產負債表）。"""
    return {p.id: state_of(p, as_of).principal for p in list_pledges(db, user_id) if p.date <= as_of}
