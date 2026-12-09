"""外匯：換匯紀錄、各幣別持有量、平均成本、現值與損益。

計算方式沿用原本試算表的「外匯」表：
- 用新台幣買入外幣：持有量增加，成本加上付出的新台幣
- 外幣利息：持有量增加、成本不變（平均成本因此下降）
- 賣出外幣換回新台幣：依平均成本扣掉成本，差額是已實現損益
- 外幣換外幣：賣出那一邊依平均成本移出的成本，轉到買入的那一邊

換匯不是消費：不會出現在明細，也不算收入或支出；牽涉新台幣時只影響銀行帳戶餘額。
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AccountType, FxForm, FxKind, FxRate, FxTrade
from app.services import accounts as account_svc
from app.services.common import ServiceError

TWD = "TWD"
CURRENCIES = [
    ("TWD", "新台幣"), ("USD", "美元"), ("JPY", "日圓"), ("EUR", "歐元"), ("CNY", "人民幣"),
    ("HKD", "港幣"), ("AUD", "澳幣"), ("GBP", "英鎊"), ("SGD", "新加坡幣"), ("CAD", "加幣"),
    ("CHF", "瑞士法郎"), ("NZD", "紐幣"), ("KRW", "韓元"), ("THB", "泰銖"), ("ZAR", "南非幣"), ("SEK", "瑞典克朗"),
]
CURRENCY_NAMES = dict(CURRENCIES)
FUNDING_TYPES = {AccountType.BANK, AccountType.CASH}  # 可以扣款／入帳的帳戶類型
TOLERANCE = Decimal("0.005")
CENT = Decimal("0.01")


# ---------------------------------------------------------------- 數字


def parse_decimal(value: str | Decimal | int | None, label: str) -> Decimal:
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        raise ServiceError(f"請輸入{label}")
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ServiceError(f"{label}格式不正確") from exc
    if not number.is_finite() or number <= 0:
        raise ServiceError(f"{label}必須大於 0")
    return number


def to_cents(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_cents(cents: int | None) -> Decimal:
    return Decimal(cents or 0) / 100


def fmt(amount: Decimal, currency: str) -> str:
    """金額顯示：新台幣、日圓、韓元不顯示小數。"""
    places = 0 if currency in (TWD, "JPY", "KRW") and amount == amount.to_integral_value() else 2
    return f"{amount:,.{places}f}"


def fmt_twd(amount: Decimal | None, signed: bool = False) -> str:
    """新台幣金額四捨五入到元。signed=True 時正數前面加 +。"""
    if amount is None:
        return "–"
    value = int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return ("+" if signed and value > 0 else "") + f"{value:,}"


def fmt_avg(rate: Decimal | None) -> str:
    """平均成本匯率顯示到小數第 4 位。"""
    return fmt_rate(rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)) if rate is not None else "–"


def fmt_rate(rate: Decimal | None) -> str:
    if rate is None:
        return "–"
    text = f"{rate:.6f}".rstrip("0").rstrip(".")
    return text


# ---------------------------------------------------------------- 持有量


@dataclass
class Holding:
    currency: str
    form: str
    qty: Decimal = Decimal(0)
    cost: Decimal = Decimal(0)  # 新台幣成本
    realized: Decimal = Decimal(0)  # 已實現損益（新台幣）

    @property
    def key(self) -> tuple[str, str]:
        return self.currency, self.form

    @property
    def avg_rate(self) -> Decimal | None:
        return self.cost / self.qty if self.qty > TOLERANCE else None

    @property
    def is_empty(self) -> bool:
        return self.qty <= TOLERANCE


@dataclass
class Book:
    holdings: dict[tuple[str, str], Holding] = field(default_factory=dict)
    # 單一帳戶的帳本不檢查：舊資料的外幣有時在帳戶之間移動（例如現金的人民幣存進銀行），不足的部分當成從別處移入
    strict: bool = True

    def get(self, currency: str, form: str) -> Holding:
        key = (currency, form)
        if key not in self.holdings:
            self.holdings[key] = Holding(currency, form)
        return self.holdings[key]

    def apply(self, t: FxTrade) -> None:
        to_qty = from_cents(t.to_amount)
        if t.kind == FxKind.INTEREST:
            self.get(t.to_currency, t.form).qty += to_qty
            return
        from_qty = from_cents(t.from_amount)
        if t.from_currency == TWD:  # 用新台幣買外幣
            h = self.get(t.to_currency, t.form)
            h.qty += to_qty
            h.cost += from_qty
            return
        src = self.get(t.from_currency, t.form)
        if src.qty + TOLERANCE < from_qty and not self.strict:
            # 只算這個帳戶本來有的部分；換到的金額按比例縮小
            to_qty = to_qty * src.qty / from_qty if from_qty else to_qty
            from_qty = src.qty
        elif src.qty + TOLERANCE < from_qty:
            name = CURRENCY_NAMES.get(t.from_currency, t.from_currency)
            raise ServiceError(
                f"{t.date:%Y/%m/%d} 賣出 {fmt(from_qty, t.from_currency)} {t.from_currency}，"
                f"但當時{name}只有 {fmt(src.qty, t.from_currency)}"
            )
        moved_cost = (src.cost / src.qty * from_qty) if src.qty else Decimal(0)
        src.qty -= from_qty
        src.cost -= moved_cost
        if src.qty <= TOLERANCE:  # 賣光時把殘餘的零頭成本清掉
            src.qty, src.cost = Decimal(0), Decimal(0)
        if t.to_currency == TWD:  # 賣外幣換回新台幣
            src.realized += to_qty - moved_cost
        else:  # 外幣換外幣：成本跟著移過去
            dst = self.get(t.to_currency, t.form)
            dst.qty += to_qty
            dst.cost += moved_cost


def _book_for(db: Session, user_id: int, as_of: dt.date | None, account_id: int | None) -> Book:
    trades = list_trades(db, user_id, as_of)
    if account_id is None:
        return build_book(trades)
    return account_books(trades)[0].get(account_id) or Book()


def account_books(trades: list[FxTrade]) -> tuple[dict[int, Book], dict[int, Decimal]]:
    """把外幣拆成各銀行帳戶各自的帳本，以及每筆賣出實現的損益。

    賣出的外幣比這個帳戶手上的多時（舊資料裡外幣會在帳戶間移動，例如現金的人民幣存進銀行），
    不足的部分連同成本從其他持有這個幣別的帳戶移過來，所以各帳戶加起來會等於全部。"""
    owners = owner_of(trades)
    books: dict[int, Book] = defaultdict(lambda: Book(strict=False))
    realized: dict[int, Decimal] = {}
    for t in sorted(trades, key=lambda x: (x.date, x.id)):
        acc = owners.get(t.id)
        if acc is None:
            continue
        book = books[acc]
        if t.kind == FxKind.EXCHANGE and t.from_currency and t.from_currency != TWD:
            h = book.get(t.from_currency, t.form)
            short = from_cents(t.from_amount) - h.qty
            for other_id, other in books.items():
                if short <= TOLERANCE:
                    break
                src = other.holdings.get((t.from_currency, t.form))
                if other_id == acc or not src or src.qty <= TOLERANCE:
                    continue
                take = min(short, src.qty)
                cost = src.cost / src.qty * take
                src.qty -= take
                src.cost -= cost
                h.qty += take
                h.cost += cost
                short -= take
        before = sum((x.realized for x in book.holdings.values()), Decimal(0))
        book.apply(t)
        after = sum((x.realized for x in book.holdings.values()), Decimal(0))
        if after != before:
            realized[t.id] = after - before
    return dict(books), realized


@dataclass
class StockFlow:
    """外幣交割的外國股票，在外幣帳本裡的樣子（不存進資料庫，每次從股票紀錄算出來）。

    買股票＝用外幣「換成」等值新台幣的股票（外幣減少，成本照平均成本移出，和匯率的差額是匯差損益）；
    賣出、股利＝用等值新台幣「換回」外幣（外幣增加，成本是當天匯率換算的新台幣）。
    沒有新台幣真的進出銀行，所以 twd_flows 會跳過它。id 是負的股票紀錄編號，不會和外匯紀錄重複。"""

    id: int
    date: dt.date
    from_currency: str
    from_amount: int
    to_currency: str
    to_amount: int
    account_id: int
    stock_trade: object
    kind: str = FxKind.EXCHANGE
    form: str = FxForm.SPOT
    rate: str = ""
    note: str = ""
    is_stock: bool = True

    @property
    def account(self):
        return self.stock_trade.account


def stock_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> list[StockFlow]:
    from app.models import Account, StockKind, StockTrade

    stmt = (select(StockTrade).join(Account, StockTrade.account_id == Account.id)
            .where(StockTrade.user_id == user_id, StockTrade.currency != TWD, Account.stock_settle == "FX",
                   StockTrade.fx_amount.is_not(None)))
    if as_of is not None:
        stmt = stmt.where(StockTrade.date <= as_of)
    out = []
    for t in db.scalars(stmt.order_by(StockTrade.date, StockTrade.id)).unique():
        twd = t.amount * 100
        if t.kind == StockKind.BUY:
            out.append(StockFlow(-t.id, t.date, t.currency, t.fx_amount, TWD, twd, t.account_id, t, rate=t.fx_rate))
        elif t.kind in (StockKind.SELL, StockKind.CASH_DIVIDEND):
            out.append(StockFlow(-t.id, t.date, TWD, twd, t.currency, t.fx_amount, t.account_id, t, rate=t.fx_rate))
    return out


def list_trades(db: Session, user_id: int, as_of: dt.date | None = None,
                account_id: int | None = None, with_stocks: bool = True) -> list[FxTrade]:
    """account_id：只看某個銀行帳戶的外幣（利息這類沒記銀行的，見 owner_of）。

    with_stocks：連同外幣交割的外國股票（StockFlow）一起算，外幣部位才會對。"""
    stmt = select(FxTrade).where(FxTrade.user_id == user_id)
    if account_id is not None:
        all_trades = list_trades(db, user_id, with_stocks=with_stocks)
        owners = owner_of(all_trades)
        return [t for t in all_trades if owners.get(t.id) == account_id and (as_of is None or t.date <= as_of)]
    if as_of is not None:
        stmt = stmt.where(FxTrade.date <= as_of)
    trades = list(db.scalars(stmt.order_by(FxTrade.date, FxTrade.id)).unique())
    if with_stocks:
        flows = stock_flows(db, user_id, as_of)
        if flows:
            trades = sorted(trades + flows, key=lambda t: (t.date, t.id))
    return trades


def owner_of(trades: list[FxTrade]) -> dict[int, int | None]:
    """每筆外幣紀錄屬於哪個銀行帳戶。

    換匯本身就記了帳戶；外幣利息沒有記，就算給當時持有那個幣別的帳戶
    （好幾個帳戶都有時，給最近一次買進那個幣別的帳戶）。"""
    held: dict[tuple[int, str], Decimal] = defaultdict(Decimal)  # (帳戶, 幣別) -> 數量
    last_buyer: dict[str, int] = {}
    result: dict[int, int | None] = {}
    for t in sorted(trades, key=lambda x: (x.date, x.id)):
        acc = t.account_id
        if acc is not None and t.from_currency and t.from_currency != TWD:
            # 賣外幣時記的帳戶如果根本沒有這個幣別（舊資料常見：外幣其實放在別家），算給真的持有的帳戶
            need = from_cents(t.from_amount) - TOLERANCE
            if held[(acc, t.from_currency)] <= TOLERANCE:
                holders = [a for (a, c), q in held.items() if c == t.from_currency and q >= need]
                if holders:
                    acc = holders[0]
        if acc is None:
            code = t.to_currency
            holders = [a for (a, c), q in held.items() if c == code and q > 0]
            acc = holders[0] if len(holders) == 1 else last_buyer.get(code, holders[0] if holders else None)
        result[t.id] = acc
        if acc is None:
            continue
        if t.from_currency and t.from_currency != TWD:
            held[(acc, t.from_currency)] -= from_cents(t.from_amount)
        if t.to_currency != TWD:
            held[(acc, t.to_currency)] += from_cents(t.to_amount)
            if t.from_currency == TWD:
                last_buyer[t.to_currency] = acc
    return result


def fx_accounts(db: Session, user_id: int) -> list:
    """有外幣紀錄的銀行帳戶（給外幣頁的頁籤用），照帳戶排序。

    不統計外幣現鈔，所以現金帳戶不列頁籤（它的外幣在賣出時會移到實際賣出的銀行，見 account_books）。"""
    ids = {a for a in owner_of(list_trades(db, user_id)).values() if a is not None}
    return [a for a in account_svc.list_accounts(db, user_id) if a.id in ids and a.type == AccountType.BANK]


def build_book(trades: list[FxTrade], strict: bool = True) -> Book:
    book = Book(strict=strict)
    for t in trades:
        book.apply(t)
    return book


# ---------------------------------------------------------------- 匯率


def latest_rate(db: Session, user_id: int, currency: str, as_of: dt.date | None = None) -> tuple[Decimal, dt.date] | None:
    """某個日期（含）以前最新的匯率：優先用你更新的目前匯率，其次用最近一次換匯的匯率。"""
    stmt = select(FxRate).where(FxRate.user_id == user_id, FxRate.currency == currency)
    if as_of is not None:
        stmt = stmt.where(FxRate.date <= as_of)
    manual = db.scalars(stmt.order_by(FxRate.date.desc(), FxRate.id.desc())).first()

    trade_rate = None
    for t in reversed(list_trades(db, user_id, as_of, with_stocks=False)):
        if t.kind != FxKind.EXCHANGE:
            continue
        if {t.from_currency, t.to_currency} == {TWD, currency}:
            twd = from_cents(t.from_amount if t.from_currency == TWD else t.to_amount)
            foreign = from_cents(t.to_amount if t.from_currency == TWD else t.from_amount)
            trade_rate = (twd / foreign, t.date)
            break

    candidates = [c for c in [(Decimal(manual.rate), manual.date) if manual else None, trade_rate] if c]
    return max(candidates, key=lambda c: c[1]) if candidates else None


def set_rate(db: Session, user_id: int, currency: str, date: dt.date | None, rate: str) -> None:
    if currency == TWD or currency not in CURRENCY_NAMES:
        raise ServiceError("幣別不正確")
    if date is None:
        raise ServiceError("請選擇日期")
    value = parse_decimal(rate, "匯率")
    existing = db.scalar(
        select(FxRate).where(FxRate.user_id == user_id, FxRate.currency == currency, FxRate.date == date)
    )
    if existing:
        existing.rate = str(value)
    else:
        db.add(FxRate(user_id=user_id, currency=currency, date=date, rate=str(value)))
    db.commit()


# ---------------------------------------------------------------- 總覽


@dataclass
class Position:
    holding: Holding
    rate: Decimal | None
    rate_date: dt.date | None

    @property
    def value(self) -> Decimal | None:
        return self.holding.qty * self.rate if self.rate is not None else None

    @property
    def unrealized(self) -> Decimal | None:
        return self.value - self.holding.cost if self.value is not None else None


@dataclass
class Overview:
    positions: list[Position]
    realized: Decimal

    @property
    def total_value(self) -> Decimal:
        return sum((p.value if p.value is not None else p.holding.cost for p in self.positions), Decimal(0))

    @property
    def total_cost(self) -> Decimal:
        return sum((p.holding.cost for p in self.positions), Decimal(0))

    @property
    def unrealized(self) -> Decimal:
        return self.total_value - self.total_cost


def overview(db: Session, user_id: int, as_of: dt.date | None = None, account_id: int | None = None) -> Overview:
    book = _book_for(db, user_id, as_of, account_id)
    order = [code for code, _ in CURRENCIES]
    positions = []
    for h in sorted(book.holdings.values(), key=lambda h: (order.index(h.currency) if h.currency in order else 99, h.form)):
        if h.is_empty:
            continue
        found = latest_rate(db, user_id, h.currency, as_of)
        positions.append(Position(h, found[0] if found else None, found[1] if found else None))
    realized = sum((h.realized for h in book.holdings.values()), Decimal(0))
    return Overview(positions, realized)


def value_at(db: Session, user_id: int, as_of: dt.date, account_id: int | None = None) -> dict[tuple[str, str], int]:
    """某天結束時各外幣部位的新台幣價值（沒有匯率時以成本計）。給資產負債表用。"""
    book = _book_for(db, user_id, as_of, account_id)
    values = {}
    for key, h in book.holdings.items():
        if h.is_empty:
            values[key] = 0
            continue
        found = latest_rate(db, user_id, h.currency, as_of)
        amount = h.qty * found[0] if found else h.cost
        values[key] = int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return values


# ---------------------------------------------------------------- 新增、修改、刪除


def can_fund(acc, keep_account_id: int | None = None) -> bool:
    """可以拿來換匯的帳戶：現金，或勾了「用於外匯」的銀行帳戶。

    修改舊紀錄時，原本用的帳戶一律保留（就算後來取消了勾選）。
    """
    if keep_account_id is not None and acc.id == keep_account_id:
        return True
    return acc.type == AccountType.CASH or (acc.type == AccountType.BANK and acc.use_fx)


def funding_accounts(db: Session, user_id: int, keep_account_id: int | None = None) -> list:
    return [
        a for a in account_svc.list_accounts(db, user_id)
        if (a.is_active or a.id == keep_account_id) and can_fund(a, keep_account_id)
    ]


def _validated(db: Session, user_id: int, *, kind, date, form, from_currency, from_amount,
               to_currency, to_amount, rate, account_id, note, keep_account_id=None) -> dict:
    if date is None:
        raise ServiceError("請選擇日期")
    try:
        kind = FxKind(kind)
        form = FxForm(form or FxForm.SPOT)
    except ValueError as exc:
        raise ServiceError("種類不正確") from exc
    if to_currency not in CURRENCY_NAMES:
        raise ServiceError("請選擇幣別")

    if kind == FxKind.INTEREST:
        if to_currency == TWD:
            raise ServiceError("新台幣利息請到明細記成收入")
        qty = parse_decimal(to_amount, "利息金額")
        return {
            "kind": kind.value, "date": date, "form": form.value, "from_currency": None,
            "from_amount": None, "to_currency": to_currency, "to_amount": to_cents(qty),
            "rate": "", "account_id": None, "note": (note or "").strip(),
        }

    if from_currency not in CURRENCY_NAMES:
        raise ServiceError("請選擇付出的幣別")
    if from_currency == to_currency:
        raise ServiceError("付出和取得的幣別不能一樣")
    paid = parse_decimal(from_amount, "付出金額")
    got = parse_decimal(to_amount, "取得金額")
    for currency, amount in ((from_currency, paid), (to_currency, got)):
        if currency == TWD and amount != amount.to_integral_value():
            raise ServiceError("新台幣金額必須是整數")

    involves_twd = TWD in (from_currency, to_currency)
    if involves_twd:
        if account_id is None:
            raise ServiceError("請選擇扣款或入帳的帳戶")
        acc = account_svc.get(db, user_id, account_id)
        if acc.type not in FUNDING_TYPES:
            raise ServiceError("扣款或入帳的帳戶必須是現金或銀行帳戶")
        if not can_fund(acc, keep_account_id):
            raise ServiceError(f"「{acc.name}」沒有勾選「用於外匯」，可以到帳戶設定裡勾選")
    else:
        account_id = None

    if rate and str(rate).strip():
        rate_value = parse_decimal(rate, "匯率")
    elif from_currency == TWD:
        rate_value = paid / got
    elif to_currency == TWD:
        rate_value = got / paid
    else:
        rate_value = got / paid

    return {
        "kind": kind.value, "date": date, "form": form.value,
        "from_currency": from_currency, "from_amount": to_cents(paid),
        "to_currency": to_currency, "to_amount": to_cents(got),
        "rate": fmt_rate(rate_value), "account_id": account_id, "note": (note or "").strip(),
    }


def _check_book(db: Session, user_id: int) -> None:
    """套用變更後，整段歷史重算一次，任何時間點都不能賣超過持有量。"""
    db.flush()
    build_book(list_trades(db, user_id))


def create(db: Session, user_id: int, **kwargs) -> FxTrade:
    trade = FxTrade(user_id=user_id, **_validated(db, user_id, **kwargs))
    db.add(trade)
    try:
        _check_book(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return trade


def get(db: Session, user_id: int, trade_id: int) -> FxTrade:
    trade = db.get(FxTrade, trade_id)
    if trade is None or trade.user_id != user_id:
        raise ServiceError("找不到這筆外匯紀錄")
    return trade


def update(db: Session, user_id: int, trade_id: int, **kwargs) -> FxTrade:
    trade = get(db, user_id, trade_id)
    kwargs.setdefault("keep_account_id", trade.account_id)
    for key, value in _validated(db, user_id, **kwargs).items():
        setattr(trade, key, value)
    try:
        _check_book(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return trade


def delete(db: Session, user_id: int, trade_id: int) -> None:
    trade = get(db, user_id, trade_id)
    db.delete(trade)
    try:
        _check_book(db, user_id)
    except ServiceError as exc:
        db.rollback()
        raise ServiceError(f"刪掉這筆之後，後面的賣出會不夠：{exc}") from exc
    db.commit()


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """各銀行帳戶因換匯產生的新台幣進出（正數為增加）。給帳戶餘額計算用。"""
    result: dict[int, int] = defaultdict(int)
    for t in list_trades(db, user_id, as_of, with_stocks=False):
        if t.account_id is None:
            continue
        if t.from_currency == TWD:
            result[t.account_id] -= (t.from_amount or 0) // 100
        if t.to_currency == TWD:
            result[t.account_id] += t.to_amount // 100
    return dict(result)


# ---------------------------------------------------------------- 每月統計


def realized_by_trade(trades: list[FxTrade]) -> dict[int, Decimal]:
    """每一筆賣出外幣換回新台幣時實現的損益。"""
    book = Book()
    result: dict[int, Decimal] = {}
    for t in trades:
        before = sum((h.realized for h in book.holdings.values()), Decimal(0))
        book.apply(t)
        after = sum((h.realized for h in book.holdings.values()), Decimal(0))
        if after != before:
            result[t.id] = after - before
    return result


@dataclass
class CurrencyMonth:
    currency: str
    bought: Decimal = Decimal(0)  # 這個月換入的外幣
    sold: Decimal = Decimal(0)  # 這個月換出的外幣
    interest: Decimal = Decimal(0)
    end_qty: Decimal = Decimal(0)  # 月底持有量（即期加現鈔）
    end_value: int | None = None  # 月底新台幣價值


@dataclass
class MonthStat:
    year: int
    month: int
    twd_in: int = 0  # 用新台幣買外幣，付出的台幣
    twd_out: int = 0  # 賣外幣換回的台幣
    interest_twd: int = 0  # 利息依月底匯率換算
    realized: Decimal = Decimal(0)
    count: int = 0
    end_value: int | None = None  # 月底外幣總現值；未來的月份為 None
    currencies: list[CurrencyMonth] = field(default_factory=list)

    @property
    def net_in(self) -> int:
        """淨投入：買外幣付出的台幣減掉換回的台幣。"""
        return self.twd_in - self.twd_out


def _month_end(year: int, month: int) -> dt.date:
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    return nxt - dt.timedelta(days=1)


def month_stat(db: Session, user_id: int, year: int, month: int, today: dt.date | None = None,
               account_id: int | None = None) -> MonthStat:
    today = today or dt.date.today()
    start, end = dt.date(year, month, 1), _month_end(year, month)
    every = list_trades(db, user_id)
    if account_id is None:
        all_trades = every
        realized = realized_by_trade(all_trades)
    else:
        owners = owner_of(every)
        all_trades = [t for t in every if owners.get(t.id) == account_id]
        realized = account_books(every)[1]
    stat = MonthStat(year, month)
    per: dict[str, CurrencyMonth] = {}

    def cur(code: str) -> CurrencyMonth:
        return per.setdefault(code, CurrencyMonth(code))

    for t in all_trades:
        if not start <= t.date <= end:
            continue
        stat.count += 1
        stat.realized += realized.get(t.id, Decimal(0))
        if t.kind == FxKind.INTEREST:
            cur(t.to_currency).interest += from_cents(t.to_amount)
            continue
        stock = getattr(t, "is_stock", False)  # 外國股票用掉／收到的外幣：沒有新台幣進出
        if t.from_currency == TWD:
            stat.twd_in += 0 if stock else (t.from_amount or 0) // 100
        else:
            cur(t.from_currency).sold += from_cents(t.from_amount)
        if t.to_currency == TWD:
            stat.twd_out += 0 if stock else t.to_amount // 100
        else:
            cur(t.to_currency).bought += from_cents(t.to_amount)

    if start <= today:
        as_of = min(end, today)
        book = _book_for(db, user_id, as_of, account_id)
        values = value_at(db, user_id, as_of, account_id)
        for (code, _form), h in book.holdings.items():
            if h.is_empty:
                continue
            c = cur(code)
            c.end_qty += h.qty
            c.end_value = (c.end_value or 0) + values.get((code, _form), 0)
        stat.end_value = sum(values.values())
        for c in per.values():
            if c.interest:
                found = latest_rate(db, user_id, c.currency, as_of)
                if found:
                    stat.interest_twd += int((c.interest * found[0]).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    order = [code for code, _ in CURRENCIES]
    stat.currencies = sorted(
        (c for c in per.values() if c.bought or c.sold or c.interest or c.end_qty),
        key=lambda c: order.index(c.currency) if c.currency in order else 99,
    )
    return stat


def year_stats(db: Session, user_id: int, year: int, today: dt.date | None = None,
               account_id: int | None = None) -> list[MonthStat]:
    return [month_stat(db, user_id, year, m, today, account_id) for m in range(1, 13)]


def trades_in_month(db: Session, user_id: int, year: int, month: int, account_id: int | None = None) -> list[FxTrade]:
    start, end = dt.date(year, month, 1), _month_end(year, month)
    return [t for t in list_trades(db, user_id, account_id=account_id)
            if start <= t.date <= end and not getattr(t, "is_stock", False)]
