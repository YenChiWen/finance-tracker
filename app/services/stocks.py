"""股票：買賣、股利、持股、平均成本、損益平衡價、損益。

計算方式（台股）：
- 手續費 = 成交金額 × 0.1425% × 折數，無條件捨去，最低為交割戶設定的最低手續費（預設 20 元）
- 證券交易稅（只有賣出）= 成交金額 × 0.3%（ETF，代號 00 開頭，為 0.1%），無條件捨去
- 買進成本 = 成交金額 + 手續費；平均成本含手續費
- 賣出：先進先出，從最早買進的那批開始扣成本（台灣券商的預設做法），實收金額減成本為已實現損益；
  持股成本＝還沒賣掉那幾批的成本，平均成本＝持股成本 ÷ 股數
- 當沖：同一天、同一交割帳戶、同一檔先有買進（或同一天買賣），賣出優先跟當天的買進配對，
  用當天買進的成本算損益，不動原本的庫存；配對到的股數交易稅減半為 0.15%
  （現股當沖降稅，2017/4/28～2027/12/31；ETF 本來就是 0.1%，不減半）
- 現金股利：存入交割戶；股票股利：按各批股數比例加股，成本不變（平均成本下降）
- 持股以「交割戶 + 股票代號」分開計算

股票是資產之間的轉換，不是消費：不出現在明細，只影響交割戶餘額與資產負債表。
"""

from __future__ import annotations

import datetime as dt
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import case, event, func, select
from sqlalchemy.orm import Session, object_session

from app.models import AccountType, StockKind, StockPrice, StockTrade
from app.services import accounts as account_svc
from app.services.common import ServiceError

FEE_RATE = Decimal("0.001425")

# 外國股票的市場：代號格式與幣別。日股代號加上 .T（和台股一樣是 4 位數字，加上後綴才分得開）
MARKETS = {"TW": ("TWD", "台股"), "US": ("USD", "美股"), "JP": ("JPY", "日股")}
MARKET_OF_CURRENCY = {cur: m for m, (cur, _) in MARKETS.items()}


def fmt_shares(n) -> str:
    """股數：整股加千分位；零碎股去掉多餘的 0（0.5000 → 0.5）。"""
    if isinstance(n, Decimal) and n != n.to_integral_value():
        whole = f"{int(n):,}"
        frac = format(n.normalize(), "f").split(".")[1]
        return f"{whole}.{frac}"
    return f"{int(n):,}"
TAX_STOCK = Decimal("0.003")
TAX_ETF = Decimal("0.001")
TAX_DAY_TRADE = Decimal("0.0015")
DAY_TRADE_TAX_FROM = dt.date(2017, 4, 28)
DAY_TRADE_TAX_UNTIL = dt.date(2027, 12, 31)  # 延長的話改這裡


# ---------------------------------------------------------------- 費用


def tax_rate(symbol: str) -> Decimal:
    return TAX_ETF if symbol.startswith("00") else TAX_STOCK


def discount_of(acc) -> Decimal:
    try:
        value = Decimal(acc.stock_fee_discount or "1")
    except InvalidOperation:
        return Decimal(1)
    return value if 0 < value <= 1 else Decimal(1)


def calc_fee(gross: Decimal, acc) -> int:
    if gross <= 0:
        return 0
    fee = int((gross * FEE_RATE * discount_of(acc)).to_integral_value(rounding=ROUND_DOWN))
    return max(fee, acc.stock_min_fee or 0)


def calc_tax(gross: Decimal, symbol: str) -> int:
    return int((gross * tax_rate(symbol)).to_integral_value(rounding=ROUND_DOWN))


def day_trade_rate(symbol: str, date: dt.date) -> Decimal:
    """當沖配對到的股數用的稅率；ETF 或不在降稅期間就和一般一樣。"""
    if symbol.startswith("00") or not (DAY_TRADE_TAX_FROM <= date <= DAY_TRADE_TAX_UNTIL):
        return tax_rate(symbol)
    return TAX_DAY_TRADE


def calc_sell_tax(price: Decimal, shares: int, day_shares: int, symbol: str, date: dt.date) -> int:
    """賣出交易稅：當沖配對到的 day_shares 股用當沖稅率，其餘用一般稅率。"""
    day_shares = max(0, min(day_shares, shares))
    rest = shares - day_shares
    tax = Decimal(0)
    if day_shares:
        tax += (price * day_shares * day_trade_rate(symbol, date)).to_integral_value(rounding=ROUND_DOWN)
    if rest:
        tax += (price * rest * tax_rate(symbol)).to_integral_value(rounding=ROUND_DOWN)
    return int(tax)


def parse_price(value) -> Decimal:
    text = str(value or "").replace(",", "").strip()
    try:
        price = Decimal(text)
    except InvalidOperation as exc:
        raise ServiceError("價格格式不正確") from exc
    if not price.is_finite() or price <= 0:
        raise ServiceError("價格必須大於 0")
    return price


def parse_int(value, label: str, allow_blank=False) -> int | None:
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        if allow_blank:
            return None
        raise ServiceError(f"請輸入{label}")
    try:
        number = int(text)
    except ValueError as exc:
        raise ServiceError(f"{label}必須是整數") from exc
    if number < 0:
        raise ServiceError(f"{label}不能是負數")
    return number


def fmt_price(value: Decimal | None) -> str:
    if value is None:
        return "–"
    text = f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def fmt_pct(value: Decimal | None) -> str:
    """+7.6%"""
    return "–" if value is None else f"{value:+.1f}%"


def fmt_int(value: Decimal | int | None, signed=False) -> str:
    if value is None:
        return "–"
    n = int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return ("+" if signed and n > 0 else "") + f"{n:,}"


# ---------------------------------------------------------------- 持股


@dataclass
class Lot:
    """一批買進（還沒賣掉的部分）。成本含買進手續費。"""

    date: dt.date
    shares: int
    cost: Decimal
    fcost: Decimal = Decimal(0)  # 外國股票：原幣成本（含手續費），用來把損益拆成股價和匯率兩部分
    odd: bool = False  # 零股（不是整張）：當沖時零股配零股、整股配整股
    locks: dict[int, int] = field(default_factory=dict)  # 質押 id → 這批被凍結的股數（質押中不能賣）

    @property
    def free(self):
        """沒被質押凍結、可以賣的股數。"""
        return self.shares - sum(self.locks.values())

    def _trim_locks(self) -> None:
        """賣掉的股數超過可用股數時（資料不完整），凍結的股數跟著減，不超過這批剩下的股數。"""
        over = sum(self.locks.values()) - self.shares
        for pid in list(self.locks):
            if over <= 0:
                break
            cut = min(over, self.locks[pid])
            self.locks[pid] -= cut
            over -= cut
            if not self.locks[pid]:
                del self.locks[pid]


@dataclass
class Holding:
    """某交割帳戶的某一檔。持股依買進批次記錄，賣出照先進先出扣。"""

    account_id: int
    symbol: str
    name: str = ""
    lots: list[Lot] = field(default_factory=list)
    realized: Decimal = Decimal(0)
    dividends: int = 0  # 累計現金股利

    @property
    def shares(self) -> int:
        return sum(lot.shares for lot in self.lots)

    @property
    def cost(self) -> Decimal:
        """還沒賣掉那幾批的成本（含買進手續費）。"""
        return sum((lot.cost for lot in self.lots), Decimal(0))

    @property
    def fx_cost(self) -> Decimal:
        """外國股票：還沒賣掉那幾批的原幣成本。"""
        return sum((lot.fcost for lot in self.lots), Decimal(0))

    @property
    def avg_cost(self) -> Decimal | None:
        shares = self.shares
        return self.cost / shares if shares else None

    def break_even(self, acc) -> Decimal | None:
        """全部賣出剛好不賺不賠的價格（扣掉賣出手續費與交易稅）。"""
        shares = self.shares
        if not shares:
            return None
        keep = 1 - FEE_RATE * discount_of(acc) - tax_rate(self.symbol)
        return self.cost / (shares * keep)

    def _take(self, lots: list[Lot], shares, free_only: bool = False) -> Decimal:
        """從 lots（依序）扣掉 shares 股，回傳扣掉的成本。free_only：只扣沒被質押凍結的部分。"""
        out = Decimal(0)
        for lot in lots:
            if not shares:
                break
            take = min(shares, lot.free if free_only else lot.shares)
            if take <= 0:
                continue
            part = lot.cost if take == lot.shares else lot.cost * take / lot.shares
            fpart = lot.fcost if take == lot.shares else lot.fcost * take / lot.shares
            lot.shares -= take
            lot.cost -= part
            lot.fcost -= fpart
            out += part
            shares -= take
            lot._trim_locks()
        self.lots = [lot for lot in self.lots if lot.shares]
        return out

    def take_fifo(self, lots: list[Lot], shares) -> Decimal:
        """先扣沒被質押的批次（先進先出）；不夠時（資料不完整）才扣質押中的。"""
        before = sum(lot.shares for lot in lots)
        out = self._take(lots, shares, free_only=True)
        rest = shares - (before - sum(lot.shares for lot in lots))
        if rest:
            out += self._take([lot for lot in lots if lot.shares], rest)
        return out

    def lock(self, pledge_id: int, shares) -> None:
        """質押：從最早買進、還沒被凍結的批次開始凍結。"""
        for lot in self.lots:
            if shares <= 0:
                break
            n = min(shares, lot.free)
            if n > 0:
                lot.locks[pledge_id] = lot.locks.get(pledge_id, 0) + n
                shares -= n

    def unlock(self, pledge_id: int, shares) -> None:
        """解除質押：這筆質押凍結的股數，從最早的批次開始解凍。"""
        for lot in self.lots:
            if shares <= 0:
                break
            n = min(shares, lot.locks.get(pledge_id, 0))
            if n:
                lot.locks[pledge_id] -= n
                if not lot.locks[pledge_id]:
                    del lot.locks[pledge_id]
                shares -= n

    def add_stock_dividend(self, shares) -> None:
        """配股：按各批股數比例分配，總成本不變（尾數給最後一批）。"""
        total = self.shares
        if not total:
            return
        left = shares
        for lot in self.lots[:-1]:
            extra = shares * lot.shares // total if isinstance(shares, int) and isinstance(total, int) \
                else shares * lot.shares / total
            lot.shares += extra
            left -= extra
        self.lots[-1].shares += left


@dataclass
class Book:
    holdings: dict[tuple[int, str], Holding] = field(default_factory=dict)
    day_trades: dict[int, int] = field(default_factory=dict)  # 賣出 id → 當沖配對到的股數

    def get(self, account_id: int, symbol: str) -> Holding:
        key = (account_id, symbol)
        if key not in self.holdings:
            self.holdings[key] = Holding(account_id, symbol)
        return self.holdings[key]

    def apply(self, t: StockTrade) -> Decimal:
        """套用一筆紀錄，回傳這筆的已實現損益。

        賣出：先跟同一天的買進配對（當沖），其餘從最早買進的那批開始扣（先進先出）。"""
        h = self.get(t.account_id, t.symbol)
        if t.name:
            h.name = t.name
        if t.kind == StockKind.BUY:
            fcost = Decimal(t.fx_amount) / 100 if t.is_foreign and t.fx_amount else Decimal(0)
            h.lots.append(Lot(t.date, t.qty, Decimal(t.amount), fcost, odd=_is_odd(t)))
        elif t.kind == StockKind.STOCK_DIVIDEND:
            if h.lots:
                h.add_stock_dividend(t.qty)
            else:  # 沒有持股卻配股（資料不完整）：當作零成本的一批
                h.lots.append(Lot(t.date, t.qty, Decimal(0)))
        elif t.kind == StockKind.CASH_DIVIDEND:
            h.dividends += t.amount
        elif t.kind == StockKind.SELL:
            held, sell = h.shares, t.qty
            if sell > held:
                raise ServiceError(
                    f"{t.date:%Y/%m/%d} 賣出 {t.symbol} {fmt_shares(sell)} 股，但當時只有 {fmt_shares(held)} 股"
                )
            today = [lot for lot in h.lots if lot.date == t.date]
            # 當沖：整股和零股分開撮合，所以整股先配整股、零股先配零股，不夠才配另一種
            whole = 0 if t.is_foreign else int(sell) // 1000 * 1000
            cost_out, matched = Decimal(0), 0
            for part, odd in ((whole, False), (sell - whole, True)):
                lots = [lot for lot in today if lot.odd == odd]
                n = min(part, sum(max(lot.free, 0) for lot in lots))
                if n:
                    cost_out += h._take(lots, n, free_only=True)
                    matched += n
            rest = min(sell - matched, sum(max(lot.free, 0) for lot in today if lot.shares))
            if rest:
                cost_out += h._take([lot for lot in today if lot.shares], rest, free_only=True)
                matched += rest
            if matched:
                self.day_trades[t.id] = matched
            if sell - matched:
                cost_out += h.take_fifo(list(h.lots), sell - matched)
            gain = Decimal(t.amount) - cost_out
            h.realized += gain
            return gain
        return Decimal(0)


# ---------------------------------------------------------------- 每個請求的快取
# 一個頁面會查很多次「某天以前的交易」和「某天以前最新的股價」（資產負債表每個月底各一次），
# 每次都從資料庫重新載入很慢。同一個 Session 裡先載入一次放在 session.info，
# 只要 Session 有寫入（flush）、commit 或 rollback 就清掉，所以不會讀到舊資料。

_CACHE_KEY = "stocks_cache"


def _cache(db: Session) -> dict:
    # 有還沒寫入（flush）的新增、修改、刪除時，快取可能少了它們：丟掉重讀，
    # 讓接下來的查詢照常自動寫入（autoflush）再讀，結果和沒有快取時一樣
    if db.new or db.dirty or db.deleted:
        db.info.pop(_CACHE_KEY, None)
        return {}
    return db.info.setdefault(_CACHE_KEY, {})


def _clear_cache(session, *args) -> None:
    session.info.pop(_CACHE_KEY, None)


for _event in ("after_flush", "after_commit", "after_rollback", "after_soft_rollback"):
    event.listen(Session, _event, _clear_cache)


def _all_trades(db: Session, user_id: int, managed: bool | None, account_id: int | None) -> list[StockTrade]:
    key = ("trades", user_id, managed, account_id)
    cache = _cache(db)
    if key not in cache:
        stmt = select(StockTrade).where(StockTrade.user_id == user_id)
        if account_id is not None:
            stmt = stmt.where(StockTrade.account_id == account_id)
        if managed is not None:
            from app.models import Account

            stmt = stmt.join(Account, StockTrade.account_id == Account.id).where(Account.managed.is_(managed))
        # 同一天先處理買進再處理賣出，先賣後買的當沖也配得到
        sells_last = case((StockTrade.kind == StockKind.SELL.value, 1), else_=0)
        trades = list(db.scalars(stmt.order_by(StockTrade.date, sells_last, StockTrade.id)).unique())
        cache[key] = (trades, [t.date for t in trades])
    return cache[key]


def list_trades(db: Session, user_id: int, as_of: dt.date | None = None,
                managed: bool | None = False, account_id: int | None = None) -> list[StockTrade]:
    """managed：False＝只有你自己的（預設，資產、報表都用這個）；True＝只有代管帳戶；None＝全部。
    account_id：只看某一個交割帳戶（股票頁的帳戶頁籤）。"""
    trades, dates = _all_trades(db, user_id, managed, account_id)
    end = len(trades) if as_of is None else bisect_right(dates, as_of)
    return trades[:end]


def recent_symbols(db: Session, user_id: int, days: int = 60) -> list[str]:
    """最近 days 天有買賣的股票代號，最近交易的排前面（給表單的代號建議清單）。"""
    since = dt.date.today() - dt.timedelta(days=days)
    rows = db.execute(
        select(StockTrade.symbol, func.max(StockTrade.date))
        .where(StockTrade.user_id == user_id, StockTrade.date >= since,
               StockTrade.kind.in_([StockKind.BUY.value, StockKind.SELL.value]))
        .group_by(StockTrade.symbol)
        .order_by(func.max(StockTrade.date).desc(), StockTrade.symbol)
    ).all()
    return [r[0] for r in rows]


def day_buy_map(db: Session, user_id: int, exclude_id: int | None = None, days: int = 120) -> dict[str, int]:
    """最近 days 天每個「帳戶|代號|日期」還能當沖配對的買進股數，給表單試算交易稅。"""
    since = dt.date.today() - dt.timedelta(days=days)
    out: dict[str, int] = defaultdict(int)
    rows = db.execute(
        select(StockTrade.id, StockTrade.kind, StockTrade.account_id, StockTrade.symbol, StockTrade.date, StockTrade.shares)
        .where(StockTrade.user_id == user_id, StockTrade.date >= since,
               StockTrade.kind.in_([StockKind.BUY.value, StockKind.SELL.value]))
    ).all()
    for i, kind, acc, symbol, date, n in rows:
        if i == exclude_id:
            continue
        out[f"{acc}|{symbol}|{date.isoformat()}"] += n if kind == StockKind.BUY.value else -n
    return {k: v for k, v in out.items() if v > 0}


def day_buy_shares(db: Session, user_id: int, account_id: int, symbol: str, date: dt.date,
                   exclude_id: int | None = None) -> int:
    """這一天這個帳戶這一檔，還能拿來當沖配對的買進股數（當天買進 − 當天其他賣出）。"""
    rows = db.execute(
        select(StockTrade.id, StockTrade.kind, StockTrade.shares).where(
            StockTrade.user_id == user_id, StockTrade.account_id == account_id,
            StockTrade.symbol == symbol, StockTrade.date == date,
            StockTrade.kind.in_([StockKind.BUY.value, StockKind.SELL.value]),
        )
    ).all()
    buys = sum(n for i, k, n in rows if k == StockKind.BUY.value)
    sells = sum(n for i, k, n in rows if k == StockKind.SELL.value and i != exclude_id)
    return max(0, buys - sells)


def _is_odd(t: StockTrade) -> bool:
    """零股買進：台股不是 1,000 股的整數倍；外國股票沒有整張，一律不算。"""
    return not t.is_foreign and t.qty % 1000 != 0


def _pledge_moves(db: Session, user_id: int) -> list[tuple]:
    """質押凍結／解凍的時間表：(日期, 順序, 帳戶, 代號, 質押 id, 股數)。順序 0＝解除、1＝質押或增加擔保。"""
    cache = _cache(db)
    key = ("pledge_moves", user_id)
    if key not in cache:
        from app.models import PledgeEventKind, StockPledge

        moves = []
        for p in db.scalars(select(StockPledge).where(StockPledge.user_id == user_id)).unique():
            moves.append((p.date, 1, p.account_id, p.symbol, p.id, p.shares))
            for e in p.events:
                if e.kind == PledgeEventKind.ADD and e.shares:
                    moves.append((e.date, 1, p.account_id, p.symbol, p.id, e.shares))
                elif e.kind == PledgeEventKind.RELEASE and e.shares:
                    moves.append((e.date, 0, p.account_id, p.symbol, p.id, -e.shares))
        moves.sort(key=lambda m: (m[0], m[1], m[4]))
        cache[key] = moves
    return cache[key]


def build_book(trades: list[StockTrade], moves: list[tuple] | None = None) -> tuple[Book, dict[int, Decimal]]:
    """依序套用紀錄。質押中的股數會被凍結，賣出時先進先出只扣沒被凍結的批次。

    同一天的順序：買進 → 解除質押 → 質押 → 賣出。"""
    book, realized = Book(), {}
    if moves is None:
        moves = []
        db = next((s for s in (object_session(t) for t in trades) if s is not None), None)
        if db is not None:
            moves = _pledge_moves(db, trades[0].user_id)
    i = 0

    def apply_moves(until: dt.date, inclusive: bool) -> None:
        nonlocal i
        while i < len(moves) and (moves[i][0] < until or (inclusive and moves[i][0] == until)):
            date, _, acc, symbol, pid, n = moves[i]
            i += 1
            h = book.holdings.get((acc, symbol))
            if h is not None:
                h.lock(pid, n) if n > 0 else h.unlock(pid, -n)

    for t in trades:
        apply_moves(t.date, t.kind == StockKind.SELL)
        gain = book.apply(t)
        if t.kind == StockKind.SELL:
            realized[t.id] = gain
    return book, realized


# ---------------------------------------------------------------- 股價


class _PriceIndex:
    """某使用者所有股票的「手動股價」和「成交價」，依日期排好，查某天以前最新的股價用二分搜尋。"""

    def __init__(self, db: Session, user_id: int):
        self.manual: dict[str, list[tuple[dt.date, int, Decimal]]] = defaultdict(list)
        for p in db.scalars(select(StockPrice).where(StockPrice.user_id == user_id)):
            self.manual[p.symbol].append((p.date, p.id, Decimal(p.price)))
        for v in self.manual.values():
            v.sort(key=lambda x: (x[0], x[1]))
        self.traded: dict[str, list[tuple[dt.date, Decimal]]] = defaultdict(list)
        for t in list_trades(db, user_id, managed=None):  # 已依日期排序
            if t.kind in (StockKind.BUY, StockKind.SELL) and t.price:
                self.traded[t.symbol].append((t.date, Decimal(t.price)))

    def latest(self, symbol: str, as_of: dt.date | None) -> tuple[Decimal, dt.date] | None:
        manual = trade = None
        rows = self.manual.get(symbol)
        if rows:
            i = len(rows) if as_of is None else bisect_right([r[0] for r in rows], as_of)
            if i:
                manual = (rows[i - 1][2], rows[i - 1][0])
        rows = self.traded.get(symbol)
        if rows:
            i = len(rows) if as_of is None else bisect_right([r[0] for r in rows], as_of)
            if i:
                trade = (rows[i - 1][1], rows[i - 1][0])
        candidates = [c for c in (manual, trade) if c]
        return max(candidates, key=lambda c: c[1]) if candidates else None


def latest_price(db: Session, user_id: int, symbol: str, as_of: dt.date | None = None) -> tuple[Decimal, dt.date] | None:
    """某天（含）以前最新的股價：你更新的股價，或最近一次買賣的成交價，取比較新的（同一天以你更新的為準）。"""
    cache = _cache(db)
    key = ("prices", user_id)
    if key not in cache:
        cache[key] = _PriceIndex(db, user_id)
    return cache[key].latest(symbol, as_of)


def currency_of(db: Session, user_id: int) -> dict[str, str]:
    """股票代號 → 幣別（沒有外國股票時是空的，台股不在裡面）。"""
    cache = _cache(db)
    key = ("currency", user_id)
    if key not in cache:
        cache[key] = {t.symbol: t.currency for t in list_trades(db, user_id, managed=None) if t.is_foreign}
    return cache[key]


def fx_rate_at(db: Session, user_id: int, currency: str, as_of: dt.date | None = None) -> Decimal | None:
    """某天（含）以前最新的匯率：外匯頁的匯率；沒有的話用外國股票紀錄裡最近一次的匯率。"""
    from app.services import fx

    found = fx.latest_rate(db, user_id, currency, as_of)
    if found:
        return found[0]
    best = None
    for t in list_trades(db, user_id, as_of, managed=None):
        if t.currency == currency and t.fx_rate:
            best = Decimal(t.fx_rate)
    return best


def twd_price(db: Session, user_id: int, symbol: str, as_of: dt.date | None = None,
              found: tuple[Decimal, dt.date] | None = None) -> Decimal | None:
    """估市值用的新台幣股價：台股就是股價；外國股票是原幣股價 × 當時匯率。"""
    found = found if found is not None else latest_price(db, user_id, symbol, as_of)
    if not found:
        return None
    currency = currency_of(db, user_id).get(symbol)
    if not currency:
        return found[0]
    rate = fx_rate_at(db, user_id, currency, as_of)
    return found[0] * rate if rate is not None else None


def set_price(db: Session, user_id: int, symbol: str, date: dt.date | None, price, commit: bool = True) -> None:
    symbol = (symbol or "").strip().upper()
    if not symbol:
        raise ServiceError("請輸入股票代號")
    if date is None:
        raise ServiceError("請選擇日期")
    value = parse_price(price)
    existing = db.scalar(
        select(StockPrice).where(StockPrice.user_id == user_id, StockPrice.symbol == symbol, StockPrice.date == date)
    )
    if existing:
        existing.price = str(value)
    else:
        db.add(StockPrice(user_id=user_id, symbol=symbol, date=date, price=str(value)))
    if commit:
        db.commit()


# ---------------------------------------------------------------- 總覽


@dataclass
class Position:
    holding: Holding
    account: object
    price: Decimal | None
    price_date: dt.date | None
    twd: Decimal | None = None  # 外國股票：換算成新台幣的股價（市值用它）
    currency: str = "TWD"

    @property
    def value(self) -> Decimal | None:
        if self.currency != "TWD":
            return self.twd * self.holding.shares if self.twd is not None else None
        return self.price * self.holding.shares if self.price is not None else None

    @property
    def unrealized(self) -> Decimal | None:
        return self.value - self.holding.cost if self.value is not None else None

    @property
    def unrealized_pct(self) -> Decimal | None:
        if self.unrealized is None or not self.holding.cost:
            return None
        return self.unrealized / self.holding.cost * 100

    @property
    def price_gain(self) -> Decimal | None:
        """外國股票未實現損益裡「股價漲跌」的部分：原幣賺賠 × 買進時的平均匯率。"""
        h = self.holding
        if self.currency == "TWD" or self.price is None or self.unrealized is None or not h.fx_cost:
            return None
        return (self.price * h.shares - h.fx_cost) * (h.cost / h.fx_cost)

    @property
    def fx_gain(self) -> Decimal | None:
        """外國股票未實現損益裡「匯率變動」的部分（其餘就是匯差）。"""
        pg = self.price_gain
        return self.unrealized - pg if pg is not None else None

    @property
    def break_even(self) -> Decimal | None:
        return self.holding.break_even(self.account)


@dataclass
class Overview:
    positions: list[Position]
    realized: Decimal
    dividends: int

    @property
    def total_value(self) -> Decimal:
        return sum((p.value if p.value is not None else p.holding.cost for p in self.positions), Decimal(0))

    @property
    def total_cost(self) -> Decimal:
        return sum((p.holding.cost for p in self.positions), Decimal(0))

    @property
    def unrealized(self) -> Decimal:
        return self.total_value - self.total_cost

    @property
    def unrealized_pct(self) -> Decimal | None:
        return self.unrealized / self.total_cost * 100 if self.total_cost else None


def _position(db: Session, user_id: int, h: Holding, acc, found, as_of: dt.date | None = None) -> Position:
    currency = currency_of(db, user_id).get(h.symbol, "TWD")
    pos = Position(h, acc, found[0] if found else None, found[1] if found else None, currency=currency)
    if currency != "TWD":
        pos.twd = twd_price(db, user_id, h.symbol, as_of, found)
    return pos


def overview(db: Session, user_id: int, as_of: dt.date | None = None, managed: bool = False,
             account_id: int | None = None) -> Overview:
    book, _ = build_book(list_trades(db, user_id, as_of, managed=managed, account_id=account_id))
    accounts = {a.id: a for a in account_svc.list_accounts(db, user_id)}
    positions = []
    for h in sorted(book.holdings.values(), key=lambda h: (h.symbol, h.account_id)):
        if not h.shares:
            continue
        found = latest_price(db, user_id, h.symbol, as_of)
        positions.append(_position(db, user_id, h, accounts[h.account_id], found, as_of))
    return Overview(
        positions,
        sum((h.realized for h in book.holdings.values()), Decimal(0)),
        sum(h.dividends for h in book.holdings.values()),
    )


def value_at(db: Session, user_id: int, as_of: dt.date, managed: bool = False,
             account_id: int | None = None) -> dict[str, int]:
    """某天結束時各股票（合併所有交割戶）的市值；沒有股價時以成本計。給資產負債表用。"""
    book, _ = build_book(list_trades(db, user_id, as_of, managed=managed, account_id=account_id))
    shares: dict[str, int] = defaultdict(int)
    cost: dict[str, Decimal] = defaultdict(Decimal)
    for h in book.holdings.values():
        shares[h.symbol] += h.shares
        cost[h.symbol] += h.cost
    values = {}
    for symbol, n in shares.items():
        if not n:
            values[symbol] = 0
            continue
        price = twd_price(db, user_id, symbol, as_of)
        amount = price * n if price is not None else cost[symbol]
        values[symbol] = int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return values


def value_by_account(db: Session, user_id: int, as_of: dt.date, managed: bool = False) -> dict[int, int]:
    """某天結束時各交割戶的股票市值；沒有股價時以成本計。給資產負債表用。"""
    book, _ = build_book(list_trades(db, user_id, as_of, managed=managed))
    prices: dict[str, Decimal | None] = {}
    values: dict[int, Decimal] = defaultdict(Decimal)
    for (account_id, symbol), h in book.holdings.items():
        if not h.shares:
            values[account_id] += 0
            continue
        if symbol not in prices:
            prices[symbol] = twd_price(db, user_id, symbol, as_of)
        price = prices[symbol]
        values[account_id] += price * h.shares if price is not None else h.cost
    return {k: int(v.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for k, v in values.items()}


def names(db: Session, user_id: int) -> dict[str, str]:
    """股票代號 → 最近一次填的名稱。"""
    result = {}
    for t in list_trades(db, user_id, managed=None):
        if t.name:
            result[t.symbol] = t.name
    return result


# ---------------------------------------------------------------- 新增、修改、刪除


def can_settle(acc, keep_account_id: int | None = None) -> bool:
    if keep_account_id is not None and acc.id == keep_account_id:
        return True
    return acc.type == AccountType.BANK and acc.use_stock


def settlement_accounts(db: Session, user_id: int, keep_account_id: int | None = None) -> list:
    return [
        a for a in account_svc.list_accounts(db, user_id)
        if (a.is_active or a.id == keep_account_id) and can_settle(a, keep_account_id)
    ]


def normalize_symbol(symbol: str, currency: str) -> str:
    """日股代號自動加上 .T（7203 → 7203.T）；美股代號大寫。"""
    symbol = (symbol or "").strip().upper()
    if currency == "JPY" and symbol and not symbol.endswith(".T"):
        symbol += ".T"
    return symbol


def _decimal(value, label: str, allow_blank=False, positive=False) -> Decimal | None:
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        if allow_blank:
            return None
        raise ServiceError(f"請輸入{label}")
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ServiceError(f"{label}格式不正確") from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ServiceError(f"{label}必須大於 0" if positive else f"{label}不能是負數")
    return number


def _foreign(db: Session, user_id: int, acc, out: dict, *, kind: StockKind, currency: str, shares, price,
             fee, tax, amount, rate, twd_amount) -> dict:
    """外國股票：原幣金額 → fx_*；換算新台幣 → amount（台幣交割時可以直接填實際扣款）。"""
    from app.services import fx

    if currency not in MARKET_OF_CURRENCY or currency == "TWD":
        raise ServiceError("市場不正確")
    cents = fx.to_cents
    out["currency"] = currency
    if kind in (StockKind.BUY, StockKind.SELL, StockKind.STOCK_DIVIDEND):
        qty = _decimal(shares, "股數", positive=True)
        if currency == "JPY" and qty != qty.to_integral_value():
            raise ServiceError("日股不能買零碎股")
        whole = qty == qty.to_integral_value()
        out["shares"] = int(qty)
        out["units"] = None if whole else format(qty.normalize(), "f")
        if kind == StockKind.STOCK_DIVIDEND:
            return out
    if kind in (StockKind.BUY, StockKind.SELL):
        p = parse_price(price)
        fee_value = _decimal(fee, "手續費", allow_blank=True) or Decimal(0)
        tax_value = _decimal(tax, "其他費用", allow_blank=True) or Decimal(0) if kind == StockKind.SELL else Decimal(0)
        gross = p * qty
        total = gross + fee_value if kind == StockKind.BUY else gross - fee_value - tax_value
        if total <= 0:
            raise ServiceError("手續費不能超過成交金額")
        out.update(price=format(p.normalize(), "f"), fx_fee=cents(fee_value), fx_tax=cents(tax_value) or None)
    else:  # 現金股利：amount 是實際入帳（扣掉預扣稅），tax 是預扣稅
        total = _decimal(amount, "股利金額", positive=True)
        withheld = _decimal(tax, "預扣稅", allow_blank=True)
        out["fx_tax"] = cents(withheld) if withheld else None
    out["fx_amount"] = cents(total)
    total = fx.from_cents(out["fx_amount"])
    twd = _decimal(twd_amount, "新台幣金額", allow_blank=True) if acc.stock_settle != "FX" else None
    if twd is not None and twd > 0:
        r = (twd / total).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        out["amount"] = int(twd.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    else:
        r = _decimal(rate, "匯率", allow_blank=True, positive=True)
        if r is None:
            found = fx.latest_rate(db, user_id, currency, out["date"])
            if not found:
                raise ServiceError(f"請填匯率（外匯頁還沒有 {currency} 的匯率）")
            r = found[0]
        out["amount"] = int((total * r).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if out["amount"] <= 0:
        raise ServiceError("換算後的新台幣金額必須大於 0")
    out["fx_rate"] = format(r.normalize(), "f")
    return out


def _validated(db: Session, user_id: int, *, kind, date, account_id, symbol, name, shares, price,
               fee, tax, amount, note, keep_account_id=None, trade_id=None,
               currency="TWD", rate="", twd_amount="", cash_account_id=None, ex_date=None,
               per_share="", div_fee="10") -> dict:
    if date is None:
        raise ServiceError("請選擇日期")
    try:
        kind = StockKind(kind)
    except ValueError as exc:
        raise ServiceError("種類不正確") from exc
    currency = (currency or "TWD").upper()
    symbol = normalize_symbol(symbol, currency)
    if not symbol:
        raise ServiceError("請輸入股票代號")
    if account_id is None:
        raise ServiceError("請選擇交割帳戶")
    acc = account_svc.get(db, user_id, account_id)
    if not can_settle(acc, keep_account_id):
        raise ServiceError(f"「{acc.name}」沒有打開「股票」開關，可以到帳戶設定裡打開")

    out = {
        "kind": kind.value, "date": date, "account_id": acc.id, "symbol": symbol,
        "name": (name or "").strip(), "note": (note or "").strip(),
        "shares": 0, "price": "", "fee": 0, "tax": 0, "amount": 0,
        "currency": "TWD", "units": None, "fx_rate": "", "fx_amount": None, "fx_fee": None, "fx_tax": None,
        "cash_account_id": None, "ex_date": None, "div_per_share": "", "div_expected": None, "div_fee": None,
    }
    if currency != "TWD":
        return _foreign(db, user_id, acc, out, kind=kind, currency=currency, shares=shares, price=price,
                        fee=fee, tax=tax, amount=amount, rate=rate, twd_amount=twd_amount)
    if kind in (StockKind.BUY, StockKind.SELL):
        n = parse_int(shares, "股數")
        if not n:
            raise ServiceError("股數必須大於 0")
        p = parse_price(price)
        gross = p * n
        fee_value = parse_int(fee, "手續費", allow_blank=True)
        fee_value = calc_fee(gross, acc) if fee_value is None else fee_value
        tax_value = 0
        if kind == StockKind.SELL:
            tax_value = parse_int(tax, "交易稅", allow_blank=True)
            if tax_value is None:
                day = day_buy_shares(db, user_id, acc.id, symbol, date, exclude_id=trade_id)
                tax_value = calc_sell_tax(p, n, day, symbol, date)
        gross_int = int(gross.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        total = gross_int + fee_value if kind == StockKind.BUY else gross_int - fee_value - tax_value
        if total <= 0:
            raise ServiceError("手續費和交易稅不能超過成交金額")
        out.update(shares=n, price=format(p.normalize(), "f"), fee=fee_value, tax=tax_value, amount=total)
    elif kind == StockKind.CASH_DIVIDEND:
        value = parse_int(amount, "股利金額")
        if not value:
            raise ServiceError("股利金額必須大於 0")
        out["amount"] = value
        if cash_account_id and int(cash_account_id) != acc.id:
            to = account_svc.get(db, user_id, int(cash_account_id))
            if to.type not in (AccountType.BANK, AccountType.STORED_VALUE):
                raise ServiceError("股利只能存到銀行或儲值帳戶")
            out["cash_account_id"] = to.id
        per = parse_price(per_share) if str(per_share or "").strip() else None
        if per is not None or ex_date is not None:
            if per is None or ex_date is None:
                raise ServiceError("除息日和每股配息要一起填")
            fee_value = parse_int(div_fee, "匯費", allow_blank=True) or 0
            out.update(ex_date=ex_date, div_per_share=format(per.normalize(), "f"), div_fee=fee_value,
                       div_expected=expected_dividend(db, user_id, acc.id, symbol, ex_date, per) - fee_value)
    else:  # 股票股利
        n = parse_int(shares, "配股股數")
        if not n:
            raise ServiceError("配股股數必須大於 0")
        out["shares"] = n
    return out


def _check_book(db: Session, user_id: int) -> None:
    db.flush()
    trades = list_trades(db, user_id, managed=None)
    build_book(trades)
    from app.services import pledges  # 質押中的股數不能賣

    pledges.check_consistency(db, user_id)
    if any(t.settles_in_fx for t in trades):  # 外幣交割：外幣部位不能不夠
        from app.services import fx

        fx._check_book(db, user_id)


def shares_before(db: Session, user_id: int, symbol: str, ex_date: dt.date) -> dict[int, Decimal]:
    """除息日前一天收盤時，各交割戶持有這檔的股數（質押中的也算，照樣領股利）。"""
    book, _ = build_book(list_trades(db, user_id, ex_date - dt.timedelta(days=1), managed=None))
    return {acc: h.shares for (acc, sym), h in book.holdings.items() if sym == symbol and h.shares > 0}


def expected_dividend(db: Session, user_id: int, account_id: int, symbol: str, ex_date: dt.date,
                      per_share: Decimal) -> int:
    shares = shares_before(db, user_id, symbol, ex_date).get(account_id, 0)
    return int((Decimal(shares) * per_share).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def create_dividends(db: Session, user_id: int, *, items: list[tuple[int, str]], **common) -> list[StockTrade]:
    """一次記好幾個證券戶的同一筆股利（各戶各一筆）；金額空白的帳戶略過。"""
    items = [(acc, amt) for acc, amt in items if str(amt or "").strip()]
    if not items:
        raise ServiceError("請至少填一個證券戶的股利金額")
    # 匯費：各自存進交割戶＝各匯一次，每戶都扣；合併匯到同一個帳戶只扣一次，
    # 算在存入帳戶那一戶，沒有的話算在第一戶
    ids = [acc for acc, _ in items]
    to = common.get("cash_account_id")
    merged = str(to or "").isdigit()
    fee_acc = int(to) if merged and int(to) in ids else ids[0]
    fee = common.pop("div_fee", "10")
    trades = []
    try:
        for acc_id, amt in items:
            values = _validated(db, user_id, account_id=acc_id, amount=amt, **common,
                                div_fee=fee if not merged or acc_id == fee_acc else "0")
            trade = StockTrade(user_id=user_id, **values)
            db.add(trade)
            _sync_deposits(db, trade)
            trades.append(trade)
        _check_book(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return trades


def _sync_deposits(db: Session, trade: StockTrade) -> None:
    """股利存到別的帳戶＝交割戶出金、存入帳戶入金（投入本金）。跟著股利一起重建。"""
    from app.models import StockDeposit

    db.flush()
    for d in db.scalars(select(StockDeposit).where(StockDeposit.trade_id == trade.id)):
        db.delete(d)
    if trade.kind != StockKind.CASH_DIVIDEND or not trade.cash_account_id:
        return
    note = f"{trade.symbol} {trade.name} 股利".replace("  ", " ")
    for acc_id, amount in ((trade.account_id, -trade.amount), (trade.cash_account_id, trade.amount)):
        db.add(StockDeposit(user_id=trade.user_id, account_id=acc_id, date=trade.date, amount=amount,
                            note=note, trade_id=trade.id))


def create(db: Session, user_id: int, **kwargs) -> StockTrade:
    trade = StockTrade(user_id=user_id, **_validated(db, user_id, **kwargs))
    db.add(trade)
    _sync_deposits(db, trade)
    try:
        _check_book(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return trade


def get(db: Session, user_id: int, trade_id: int) -> StockTrade:
    trade = db.get(StockTrade, trade_id)
    if trade is None or trade.user_id != user_id:
        raise ServiceError("找不到這筆股票紀錄")
    return trade


def update(db: Session, user_id: int, trade_id: int, **kwargs) -> StockTrade:
    trade = get(db, user_id, trade_id)
    kwargs.setdefault("keep_account_id", trade.account_id)
    kwargs.setdefault("trade_id", trade.id)
    for key, value in _validated(db, user_id, **kwargs).items():
        setattr(trade, key, value)
    _sync_deposits(db, trade)
    try:
        _check_book(db, user_id)
    except ServiceError:
        db.rollback()
        raise
    db.commit()
    return trade


def delete(db: Session, user_id: int, trade_id: int) -> None:
    trade = get(db, user_id, trade_id)
    from app.models import StockDeposit

    for d in db.scalars(select(StockDeposit).where(StockDeposit.trade_id == trade.id)):
        db.delete(d)
    db.delete(trade)
    try:
        _check_book(db, user_id)
    except ServiceError as exc:
        db.rollback()
        raise ServiceError(f"刪掉這筆之後，後面的賣出會不夠：{exc}") from exc
    db.commit()


def twd_flows(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """各交割戶因股票產生的新台幣進出（正數為增加）。"""
    result: dict[int, int] = defaultdict(int)
    for t in list_trades(db, user_id, as_of, managed=None):
        if t.settles_in_fx:  # 外幣交割：進出的是外幣部位（見 fx.list_trades）
            continue
        if t.kind == StockKind.BUY:
            result[t.account_id] -= t.amount
        elif t.kind in (StockKind.SELL, StockKind.CASH_DIVIDEND):
            result[t.cash_to] += t.amount
    return dict(result)


# ---------------------------------------------------------------- 每月統計


@dataclass
class MonthStat:
    year: int
    month: int
    bought: int = 0  # 買進付出（含手續費）
    sold: int = 0  # 賣出實收
    dividends: int = 0
    fees: int = 0  # 手續費 + 交易稅
    realized: Decimal = Decimal(0)
    count: int = 0
    end_value: int | None = None


def _month_end(year: int, month: int) -> dt.date:
    return dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)


def year_stats(db: Session, user_id: int, year: int, today: dt.date | None = None,
               managed: bool = False, account_id: int | None = None) -> list[MonthStat]:
    today = today or dt.date.today()
    trades = list_trades(db, user_id, managed=managed, account_id=account_id)
    _, realized = build_book(trades)
    stats = []
    for m in range(1, 13):
        start, end = dt.date(year, m, 1), _month_end(year, m)
        s = MonthStat(year, m)
        for t in trades:
            if not start <= t.date <= end:
                continue
            s.count += 1
            s.fees += t.fee + t.tax
            if t.kind == StockKind.BUY:
                s.bought += t.amount
            elif t.kind == StockKind.SELL:
                s.sold += t.amount
                s.realized += realized.get(t.id, Decimal(0))
            elif t.kind == StockKind.CASH_DIVIDEND:
                s.dividends += t.amount
        if start <= today:
            s.end_value = sum(value_at(db, user_id, min(end, today), managed, account_id).values())
        stats.append(s)
    return stats


def trades_in_month(db: Session, user_id: int, year: int, month: int, managed: bool = False,
                    account_id: int | None = None) -> list[StockTrade]:
    start, end = dt.date(year, month, 1), _month_end(year, month)
    return [t for t in list_trades(db, user_id, managed=managed, account_id=account_id) if start <= t.date <= end]


# ---------------------------------------------------------------- 個股與查詢


@dataclass
class SymbolSummary:
    symbol: str
    name: str
    trades: list[StockTrade]  # 由新到舊
    realized_by_trade: dict[int, Decimal]
    day_trades: dict[int, int]  # 賣出 id → 當沖股數
    positions: list[Position]  # 目前仍持有的（依交割帳戶）
    shares: int
    cost: Decimal
    realized: Decimal
    dividends: int
    bought_shares: int
    sold_shares: int
    price: Decimal | None
    price_date: dt.date | None

    @property
    def value(self) -> Decimal | None:
        if not self.shares:
            return None
        if self.positions:  # 外國股票：各帳戶已經換算成新台幣
            vals = [p.value for p in self.positions]
            return sum(vals, Decimal(0)) if None not in vals else None
        return self.price * self.shares if self.price is not None else None

    @property
    def unrealized(self) -> Decimal | None:
        return self.value - self.cost if self.value is not None else None

    @property
    def total_return(self) -> Decimal:
        """已實現 + 未實現 + 股利。"""
        return self.realized + (self.unrealized or 0) + self.dividends

    @property
    def unrealized_pct(self) -> Decimal | None:
        """未實現損益 ÷ 目前持股成本。"""
        return self.unrealized / self.cost * 100 if self.unrealized is not None and self.cost else None

    @property
    def total_return_pct(self) -> Decimal | None:
        """總報酬 ÷ 累計買進投入的金額（含手續費）。"""
        invested = sum(t.amount for t in self.trades if t.kind == StockKind.BUY)
        return self.total_return / invested * 100 if invested else None


def symbol_summary(db: Session, user_id: int, symbol: str, managed: bool = False,
                   account_id: int | None = None) -> SymbolSummary | None:
    symbol = symbol.strip().upper()
    all_trades = list_trades(db, user_id, managed=managed, account_id=account_id)
    mine = [t for t in all_trades if t.symbol == symbol]
    if not mine:
        return None
    book, realized = build_book(all_trades)
    holdings = [h for h in book.holdings.values() if h.symbol == symbol]
    accounts = {a.id: a for a in account_svc.list_accounts(db, user_id)}
    found = latest_price(db, user_id, symbol)
    price, price_date = (found if found else (None, None))
    positions = [_position(db, user_id, h, accounts[h.account_id], found) for h in holdings if h.shares]
    return SymbolSummary(
        symbol=symbol,
        name=names(db, user_id).get(symbol, ""),
        trades=list(reversed(mine)),
        realized_by_trade={t.id: realized[t.id] for t in mine if t.id in realized},
        day_trades={t.id: book.day_trades[t.id] for t in mine if t.id in book.day_trades},
        positions=positions,
        shares=sum(h.shares for h in holdings),
        cost=sum((h.cost for h in holdings), Decimal(0)),
        realized=sum((h.realized for h in holdings), Decimal(0)),
        dividends=sum(h.dividends for h in holdings),
        bought_shares=sum(t.qty for t in mine if t.kind == StockKind.BUY),
        sold_shares=sum(t.qty for t in mine if t.kind == StockKind.SELL),
        price=price,
        price_date=price_date,
    )


@dataclass
class SymbolHit:
    symbol: str
    name: str
    shares: int
    count: int
    last_date: dt.date


def search(db: Session, user_id: int, query: str = "", managed: bool = False,
           account_id: int | None = None) -> list[SymbolHit]:
    """依代號或名稱查詢交易過的股票（包含已經賣光的）。空字串列出全部。"""
    q = query.strip().upper()
    all_trades = list_trades(db, user_id, managed=managed, account_id=account_id)
    book, _ = build_book(all_trades)
    stock_names = names(db, user_id)
    hits: dict[str, SymbolHit] = {}
    for t in all_trades:
        hit = hits.get(t.symbol)
        if hit is None:
            hit = hits[t.symbol] = SymbolHit(t.symbol, stock_names.get(t.symbol, ""), 0, 0, t.date)
        hit.count += 1
        hit.last_date = max(hit.last_date, t.date)
    for h in book.holdings.values():
        if h.symbol in hits:
            hits[h.symbol].shares += h.shares
    result = [h for h in hits.values() if not q or q in h.symbol or q in h.name.upper()]
    return sorted(result, key=lambda h: (-(h.shares > 0), -h.last_date.toordinal(), h.symbol))


def trading_accounts(db: Session, user_id: int) -> list:
    """有股票交易的交割帳戶（股票頁的帳戶頁籤）：自己的在前、代管的在後。"""
    used = set(db.scalars(select(StockTrade.account_id).where(StockTrade.user_id == user_id).distinct()))
    accs = [a for a in account_svc.list_accounts(db, user_id) if a.id in used or (a.use_stock and a.is_active)]
    return sorted(accs, key=lambda a: (bool(a.managed), a.sort_order, a.id))


def has_managed(db: Session, user_id: int) -> bool:
    """有沒有代管帳戶（股票頁要不要顯示「我的／代管」切換）。"""
    return any(a.managed and a.use_stock for a in account_svc.list_accounts(db, user_id))


@dataclass
class PricedHolding:
    """某天持有的一檔股票（合併所有交割戶）和當時用來估市值的股價。"""

    symbol: str
    name: str
    shares: int
    price: Decimal | None
    price_date: dt.date | None
    rate: Decimal | None = None  # 外國股票：換算新台幣的匯率

    @property
    def value(self) -> int | None:
        if self.price is None:
            return None
        return int((self.price * self.shares * (self.rate or 1)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def holdings_at(db: Session, user_id: int, as_of: dt.date, managed: bool = False) -> list[PricedHolding]:
    """某天結束時持有的股票和當時的股價，給資產負債表「調整月底股價」用。"""
    book, _ = build_book(list_trades(db, user_id, as_of, managed=managed))
    shares: dict[str, int] = defaultdict(int)
    for h in book.holdings.values():
        shares[h.symbol] += h.shares
    label = names(db, user_id)
    out = []
    for symbol in sorted(s for s, n in shares.items() if n):
        found = latest_price(db, user_id, symbol, as_of)
        currency = currency_of(db, user_id).get(symbol)
        out.append(PricedHolding(symbol, label.get(symbol, ""), shares[symbol],
                                 found[0] if found else None, found[1] if found else None,
                                 fx_rate_at(db, user_id, currency, as_of) if currency else None))
    return out


# ---------------------------------------------------------------- 走勢圖


@dataclass
class TrendPoint:
    date: dt.date
    value: int  # 月底市值（沒有股價時以成本計）
    cost: int  # 月底持股成本


def trend(db: Session, user_id: int, months: int | None = 24, today: dt.date | None = None,
          managed: bool = False, account_id: int | None = None) -> list[TrendPoint]:
    """每月底的股票市值與持股成本；months=None 表示從第一筆紀錄開始。"""
    today = today or dt.date.today()
    trades = list_trades(db, user_id, managed=managed, account_id=account_id)
    if not trades:
        return []
    first = trades[0].date
    y, m = today.year, today.month
    ends = []
    while True:
        end = min(_month_end(y, m), today)
        if end < first or (months is not None and len(ends) >= months):
            break
        ends.append(end)
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    ends.reverse()
    # 股價：手動更新的股價與成交價，依日期排好，逐月往前推
    prices: dict[str, list[tuple[dt.date, Decimal]]] = defaultdict(list)
    for p in db.scalars(select(StockPrice).where(StockPrice.user_id == user_id)):
        prices[p.symbol].append((p.date, Decimal(p.price)))
    for t in list_trades(db, user_id, managed=None):
        if t.kind in (StockKind.BUY, StockKind.SELL) and t.price:
            prices[t.symbol].append((t.date, Decimal(t.price)))
    for v in prices.values():
        v.sort(key=lambda x: x[0])

    def price_at(symbol: str, d: dt.date) -> Decimal | None:
        found = None
        for pd, pr in prices.get(symbol, ()):
            if pd > d:
                break
            found = pr
        return found

    foreign = currency_of(db, user_id)
    book, i, out = Book(), 0, []
    for end in ends:
        while i < len(trades) and trades[i].date <= end:
            book.apply(trades[i])
            i += 1
        shares: dict[str, int] = defaultdict(int)
        cost: dict[str, Decimal] = defaultdict(Decimal)
        for h in book.holdings.values():
            shares[h.symbol] += h.shares
            cost[h.symbol] += h.cost
        value = Decimal(0)
        for symbol, n in shares.items():
            if n:
                p = price_at(symbol, end)
                if p is not None and symbol in foreign:
                    rate = fx_rate_at(db, user_id, foreign[symbol], end)
                    p = p * rate if rate is not None else None
                value += p * n if p is not None else cost[symbol]
        out.append(TrendPoint(end, int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
                              int(sum(cost.values(), Decimal(0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))))
    return out


@dataclass
class TrendChart:
    width: int
    height: int
    ticks: list  # (y, label)
    points: list  # dict: x, vy, cy, label, value, cost
    value_path: str
    cost_path: str
    area_path: str
    show_every: int


def trend_chart(points: list[TrendPoint], width: int = 640, height: int = 220) -> TrendChart | None:
    if len(points) < 2:
        return None
    left, right, top, bottom = 64, 12, 10, 26
    hi = max(max(p.value, p.cost) for p in points)
    lo = min(min(p.value, p.cost) for p in points)
    lo = 0 if lo >= 0 and lo < hi * 0.5 else lo
    span = hi - lo or 1
    raw = span / 4
    mag = 10 ** (len(str(int(raw))) - 1)
    step = next(s * mag for s in (1, 2, 2.5, 5, 10) if s * mag >= raw)
    lo = (lo // step) * step
    hi = lo + step * 4 if lo + step * 4 >= hi else lo + step * 5
    n = int(round((hi - lo) / step))
    ph = height - top - bottom
    pw = width - left - right
    ys = lambda v: top + ph - (v - lo) / (hi - lo) * ph

    def label(v):
        v = int(v)
        if abs(v) >= 10_000:
            return f"{v / 10_000:,.0f}萬" if v % 10_000 == 0 or abs(v) >= 100_000 else f"{v / 10_000:,.1f}萬"
        return f"{v:,}"

    ticks = [(round(ys(lo + step * k), 1), label(lo + step * k)) for k in range(n + 1)]
    pts = []
    for k, p in enumerate(points):
        x = left + pw * k / (len(points) - 1)
        pts.append({"x": round(x, 1), "vy": round(ys(p.value), 1), "cy": round(ys(p.cost), 1),
                    "label": f"{p.date:%Y/%m}", "short": f"{p.date:%y/%m}" if p.date.month == 1 or k == 0 else f"{p.date.month}月",
                    "value": p.value, "cost": p.cost, "gain": p.value - p.cost})
    vpath = "M" + " L".join(f"{q['x']},{q['vy']}" for q in pts)
    cpath = "M" + " L".join(f"{q['x']},{q['cy']}" for q in pts)
    base = round(ys(max(lo, 0)) if lo <= 0 else top + ph, 1)
    area = vpath + f" L{pts[-1]['x']},{base} L{pts[0]['x']},{base} Z"
    return TrendChart(width, height, ticks, pts, vpath, cpath, area, max(1, -(-len(pts) // 8)))
