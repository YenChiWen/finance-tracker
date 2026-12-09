"""股票申購（抽籤）：扣款、退款、中籤轉成買進，以及每年的統計。"""

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import StockSubscription, StockTrade
from app.models import SubscriptionResult as R
from app.services import accounts as account_svc
from app.services import stocks as stock_svc
from app.services.common import ServiceError

SUB_FEE = 20  # 申購手續費
WIN_FEE = 50  # 中籤工本費（未中籤時一起退回）


def default_deducted(price: Decimal, shares: int) -> int:
    return int((price * shares).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) + SUB_FEE + WIN_FEE


def list_all(db: Session, user_id: int, year: int | None = None, account_id: int | None = None) -> list[StockSubscription]:
    stmt = select(StockSubscription).where(StockSubscription.user_id == user_id)
    if year:
        stmt = stmt.where(StockSubscription.date >= dt.date(year, 1, 1), StockSubscription.date <= dt.date(year, 12, 31))
    if account_id:
        stmt = stmt.where(StockSubscription.account_id == account_id)
    return list(db.scalars(stmt.order_by(StockSubscription.date.desc(), StockSubscription.id.desc())).unique())


def get(db: Session, user_id: int, sub_id: int) -> StockSubscription:
    sub = db.get(StockSubscription, sub_id)
    if sub is None or sub.user_id != user_id:
        raise ServiceError("找不到這筆申購")
    return sub


def _int(value, label: str, *, blank=None) -> int | None:
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        return blank
    try:
        return int(text)
    except ValueError as exc:
        raise ServiceError(f"{label}必須是整數") from exc


def _fields(db, user_id, *, date, account_id, symbol, name, count, shares, price, deducted, result,
            refund_date, refund, note) -> dict:
    if date is None:
        raise ServiceError("請選擇扣款日期")
    if account_id is None:
        raise ServiceError("請選擇扣款帳戶")
    acc = account_svc.get(db, user_id, account_id)
    if not stock_svc.can_settle(acc):
        raise ServiceError(f"「{acc.name}」沒有打開「股票」開關")
    try:
        result = R(result or R.PENDING)
    except ValueError as exc:
        raise ServiceError("結果不正確") from exc
    n_shares = _int(shares, "股數", blank=0) or 0
    p = stock_svc.parse_price(price) if str(price or "").strip() else None
    amount = _int(deducted, "扣款金額")
    if amount is None:
        if p is None or not n_shares:
            raise ServiceError("請輸入扣款金額，或承銷價和股數")
        amount = default_deducted(p, n_shares)
    if amount <= 0:
        raise ServiceError("扣款金額必須大於 0")
    n = _int(count, "檔數", blank=1) or 1
    back = _int(refund, "退款金額")
    if result == R.LOST:
        if back is None:
            back = amount - SUB_FEE * n
        if back < 0 or back > amount:
            raise ServiceError("退款金額不正確")
        if refund_date is None:
            raise ServiceError("請輸入退款日期")
        if refund_date < date:
            raise ServiceError("退款日期不能早於扣款日期")
    else:
        back, refund_date = None, None
    if result == R.WON and (p is None or not n_shares):
        raise ServiceError("中籤要有承銷價和股數，才能記成買進")
    return {
        "date": date, "account_id": acc.id, "symbol": (symbol or "").strip().upper(), "name": (name or "").strip(),
        "count": n, "shares": n_shares, "price": format(p.normalize(), "f") if p is not None else "",
        "deducted": amount, "result": result.value, "refund_date": refund_date, "refund": back,
        "note": (note or "").strip(),
    }


def _sync_trade(db: Session, user_id: int, sub: StockSubscription) -> None:
    """中籤：建立或更新對應的買進（金額＝扣款）；不是中籤：刪掉之前建立的買進。"""
    trade = db.get(StockTrade, sub.trade_id) if sub.trade_id else None
    if sub.result != R.WON:
        if trade is not None:
            db.delete(trade)
            sub.trade_id = None
        return
    if not sub.symbol:
        raise ServiceError("中籤要填股票代號")
    gross = int((Decimal(sub.price) * sub.shares).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    fee = sub.deducted - gross
    if fee < 0:
        raise ServiceError("扣款金額比承銷價 × 股數還少")
    values = {"date": sub.date, "kind": "buy", "account_id": sub.account_id, "symbol": sub.symbol, "name": sub.name,
              "shares": sub.shares, "price": sub.price, "fee": fee, "tax": 0, "amount": sub.deducted,
              "note": "申購中籤"}
    if trade is None:
        trade = StockTrade(user_id=user_id, **values)
        db.add(trade)
        db.flush()
        sub.trade_id = trade.id
    else:
        for k, v in values.items():
            setattr(trade, k, v)


def create(db: Session, user_id: int, **kwargs) -> StockSubscription:
    sub = StockSubscription(user_id=user_id, **_fields(db, user_id, **kwargs))
    db.add(sub)
    db.flush()
    _sync_trade(db, user_id, sub)
    db.commit()
    return sub


def update(db: Session, user_id: int, sub_id: int, **kwargs) -> StockSubscription:
    sub = get(db, user_id, sub_id)
    for k, v in _fields(db, user_id, **kwargs).items():
        setattr(sub, k, v)
    _sync_trade(db, user_id, sub)
    _check_stocks(db, user_id, "改成這樣之後")
    db.commit()
    return sub


def _check_stocks(db: Session, user_id: int, what: str) -> None:
    """中籤的買進被改掉或刪掉時，後面的賣出、質押不能因此不夠。"""
    from app.services import stocks

    try:
        stocks._check_book(db, user_id)
    except ServiceError as exc:
        db.rollback()
        raise ServiceError(f"{what}，後面的賣出會不夠：{exc}") from exc


def delete(db: Session, user_id: int, sub_id: int) -> None:
    sub = get(db, user_id, sub_id)
    if sub.trade_id:
        trade = db.get(StockTrade, sub.trade_id)
        if trade is not None:
            db.delete(trade)
    db.delete(sub)
    _check_stocks(db, user_id, "刪掉這筆申購（中籤的買進也會一起刪掉）之後")
    db.commit()


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """扣款（−）與未中籤退款（＋）對交割戶的影響。中籤的由那筆買進負責。"""
    result: dict[int, int] = defaultdict(int)
    for s in list_all(db, user_id):
        if s.result == R.WON:
            continue
        if as_of is None or s.date <= as_of:
            result[s.account_id] -= s.deducted
        if s.refund is not None and s.refund_date and (as_of is None or s.refund_date <= as_of):
            result[s.account_id] += s.refund
    return dict(result)


def fees_between(db: Session, user_id: int, start: dt.date, end: dt.date) -> int:
    """這段期間未中籤花掉的手續費（以扣款日計）。"""
    return sum(s.fee for s in list_all(db, user_id) if start <= s.date <= end)


@dataclass
class YearStat:
    year: int
    count: int = 0  # 申購檔數
    won: int = 0
    lost: int = 0
    pending: int = 0
    fees: int = 0  # 未中籤的手續費
    deducted: int = 0  # 總扣款（看資金卡多少）


def year_stats(db: Session, user_id: int, account_id: int | None = None) -> list[YearStat]:
    stats: dict[int, YearStat] = {}
    for s in list_all(db, user_id, account_id=account_id):
        st = stats.setdefault(s.date.year, YearStat(s.date.year))
        st.count += s.count
        st.deducted += s.deducted
        if s.result == R.WON:
            st.won += s.count
        elif s.result == R.LOST:
            st.lost += s.count
            st.fees += s.fee
        else:
            st.pending += s.count
    return sorted(stats.values(), key=lambda x: x.year, reverse=True)


# ---------------------------------------------------------------- 舊資料轉換

LEGACY = re.compile(
    r"股票申購(?:\s*(\d+)\s*檔)?未中籤（扣\s*([\d,]+)，(\d{1,2})/(\d{1,2})\s*前?退回\s*([\d,]+)）"
)


def parse_legacy(note: str, date: dt.date) -> dict | None:
    """把匯入時記成「股票申購手續費」支出的備註拆回扣款、退款。認不出來回傳 None。"""
    m = LEGACY.search(note or "")
    if not m:
        return None
    n, deducted, mm, dd, refund = m.groups()
    year = date.year + (1 if int(mm) < date.month else 0)  # 12 月扣、1 月退
    return {
        "count": int(n) if n else 1,
        "deducted": int(deducted.replace(",", "")),
        "refund_date": dt.date(year, int(mm), int(dd)),
        "refund": int(refund.replace(",", "")),
    }
