"""自動更新股價與匯率（每天一次，也可以在股票、外匯頁按「立即更新」）。

只會「下載」公開的行情，不會送出任何你的資料：
- 上市股票、ETF：證交所 OpenAPI 每日收盤價
- 上櫃股票：櫃買中心 OpenAPI 每日收盤價
- 匯率：open.er-api.com 每日中間價（台銀牌告網頁有機器人驗證，不能直接抓）
- 美股、日股：Yahoo Finance 的公開行情（只送出股票代號，例如 AAPL、7203.T）
"""

import datetime as dt
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
# 證交所「每日收盤行情」：當天下午就有資料（OpenAPI 常常要到晚上或隔天才更新）
TWSE_DAILY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={date}&type=ALLBUT0999&response=json"
FX_URL = "https://open.er-api.com/v6/latest/TWD"
# 美股、日股：日線收盤價。{symbol} 是 AAPL、7203.T 這種代號
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&{span}"
TIMEOUT = 20


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "finance-tracker/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310（固定的 https 網址）
        return json.loads(resp.read().decode("utf-8"))


def _yahoo_closes(symbol: str, span: str) -> list[tuple[dt.date, Decimal]]:
    """Yahoo 日線收盤價（依日期排好，日期用交易所當地時間）。"""
    from urllib.parse import quote

    req = urllib.request.Request(YAHOO_URL.format(symbol=quote(symbol), span=span),
                                 headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310（固定的 https 網址）
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # 查無此代號
            return []
        raise
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return []
    r = result[0]
    offset = int(r.get("meta", {}).get("gmtoffset") or 0)
    closes = ((r.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out = []
    for ts, c in zip(r.get("timestamp") or [], closes, strict=False):
        if c is None:
            continue
        day = (dt.datetime.fromtimestamp(ts + offset, dt.UTC)).date()
        out.append((day, Decimal(str(round(c, 4))).normalize()))
    return out


def fetch_foreign_price(symbol: str) -> tuple[Decimal, dt.date] | None:
    """美股、日股最近一個交易日的收盤價。"""
    rows = _yahoo_closes(symbol, "range=5d")
    return (rows[-1][1], rows[-1][0]) if rows else None


def fetch_foreign_month_close(symbol: str, year: int, month: int) -> tuple[Decimal, dt.date] | None:
    """美股、日股某個月最後一個交易日的收盤價。"""
    start = dt.datetime(year, month, 1, tzinfo=dt.UTC)
    end = dt.datetime.combine(_month_end(year, month) + dt.timedelta(days=1), dt.time(), tzinfo=dt.UTC)
    rows = [r for r in _yahoo_closes(symbol, f"period1={int(start.timestamp())}&period2={int(end.timestamp())}")
            if r[0].year == year and r[0].month == month]
    return (rows[-1][1], rows[-1][0]) if rows else None


def _roc_date(text: str) -> dt.date | None:
    """民國日期 1151120 → 2026-11-20。"""
    try:
        text = text.strip()
        return dt.date(int(text[:-4]) + 1911, int(text[-4:-2]), int(text[-2:]))
    except (ValueError, AttributeError, IndexError):
        return None


def _num(text) -> Decimal | None:
    try:
        v = Decimal(str(text).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return v if v > 0 else None


def fetch_stock_prices() -> dict[str, tuple[Decimal, dt.date]]:
    """{代號: (收盤價, 日期)}。上市、上櫃都抓，其中一邊失敗不影響另一邊。"""
    out: dict[str, tuple[Decimal, dt.date]] = {}
    for url, code_key, price_key in ((TPEX_URL, "SecuritiesCompanyCode", "Close"),
                                     (TWSE_URL, "Code", "ClosingPrice")):
        try:
            rows = _get_json(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("下載股價失敗 %s：%s", url, exc)
            continue
        for row in rows:
            price, date = _num(row.get(price_key)), _roc_date(row.get("Date", ""))
            if price and date:
                out[str(row.get(code_key, "")).strip().upper()] = (price, date)
    # 上市：如果「每日收盤行情」已經有今天的資料，用它（比 OpenAPI 新）
    for code, price, date in _twse_today():
        if code not in out or out[code][1] < date:
            out[code] = (price, date)
    return out


def _twse_today(today: dt.date | None = None) -> list[tuple[str, Decimal, dt.date]]:
    today = today or dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    try:
        data = _get_json(TWSE_DAILY_URL.format(date=today.strftime("%Y%m%d")))
    except Exception as exc:  # noqa: BLE001
        log.warning("下載證交所每日收盤行情失敗：%s", exc)
        return []
    if data.get("stat") != "OK":  # 假日或還沒公布
        return []
    out = []
    for table in data.get("tables", []):
        fields = table.get("fields") or []
        if "證券代號" not in fields or "收盤價" not in fields:
            continue
        ci, pi = fields.index("證券代號"), fields.index("收盤價")
        for row in table.get("data", []):
            price = _num(row[pi]) if len(row) > pi else None
            if price:
                out.append((str(row[ci]).strip().upper(), price, today))
    return out


def fetch_fx_rates() -> tuple[dict[str, Decimal], dt.date]:
    """{幣別: 1 單位外幣 = 多少新台幣}。"""
    data = _get_json(FX_URL)
    if data.get("result") != "success":
        raise RuntimeError("匯率服務回傳錯誤")
    date = dt.datetime.fromtimestamp(data.get("time_last_update_unix", time.time()), dt.UTC).date()
    rates = {}
    for cur, per_twd in data.get("rates", {}).items():
        if per_twd:
            rates[cur] = (Decimal(1) / Decimal(str(per_twd))).quantize(Decimal("0.0001"))
    return rates, date


@dataclass
class Result:
    stocks: list[str] = field(default_factory=list)  # "2330 2,000"
    fx: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def message(self) -> str:
        parts = []
        if self.stocks:
            parts.append(f"股價 {len(self.stocks)} 檔")
        if self.fx:
            parts.append(f"匯率 {len(self.fx)} 種")
        msg = ("已更新：" + "、".join(parts)) if parts else "沒有需要更新的股票或外幣"
        return msg + ("（" + "；".join(self.errors) + "）" if self.errors else "")


def _held_symbols(db: Session, user_id: int) -> set[str]:
    from app.services import stocks

    book, _ = stocks.build_book(stocks.list_trades(db, user_id, managed=None))
    return {sym for (_acc, sym), h in book.holdings.items() if h.shares > 0}


def _held_currencies(db: Session, user_id: int) -> set[str]:
    from app.services import fx

    from app.services import stocks

    book = fx.build_book(fx.list_trades(db, user_id))
    held = {cur for (cur, _form), h in book.holdings.items() if h.qty > 0 and cur != fx.TWD}
    # 持有外國股票（台幣交割也一樣）：要有匯率才能換算市值
    foreign = stocks.currency_of(db, user_id)
    return held | {foreign[s] for s in _held_symbols(db, user_id) if s in foreign}


def update_user(db: Session, user_id: int, prices=None, rates=None) -> Result:
    """把持有中的股票、外幣更新成最新的收盤價、匯率。prices/rates 可以先抓好傳進來（多個使用者共用）。"""
    from app.services import fx, stocks

    from app.config import get_settings
    from app.models import FxRate, StockPrice

    # 示範資料會自己產生「今天」的假價格，日期比公開資料新，會蓋過真實行情；示範模式下先刪掉
    demo = get_settings().demo_mode

    def drop_newer(model, key_col, key, date):
        if demo:
            db.query(model).filter(model.user_id == user_id, key_col == key, model.date > date).delete()

    res = Result()
    symbols, currencies = _held_symbols(db, user_id), _held_currencies(db, user_id)
    foreign = {s for s in symbols if s in stocks.currency_of(db, user_id)}
    symbols -= foreign
    for sym in sorted(foreign):
        try:
            found = fetch_foreign_price(sym)
        except Exception as exc:  # noqa: BLE001
            res.errors.append(f"{sym} 股價下載失敗：{exc}")
            continue
        if not found:
            res.errors.append(f"找不到 {sym} 的收盤價")
            continue
        price, date = found
        drop_newer(StockPrice, StockPrice.symbol, sym, date)
        stocks.set_price(db, user_id, sym, date, str(price))
        res.stocks.append(f"{sym} {price:,}")
    if symbols:
        try:
            prices = prices if prices is not None else fetch_stock_prices()
        except Exception as exc:  # noqa: BLE001
            prices = {}
            res.errors.append(f"股價下載失敗：{exc}")
        for sym in sorted(symbols):
            if sym in prices:
                price, date = prices[sym]
                drop_newer(StockPrice, StockPrice.symbol, sym, date)
                stocks.set_price(db, user_id, sym, date, str(price))
                res.stocks.append(f"{sym} {price:,}")
        missing = symbols - set(prices)
        if prices and missing:
            res.errors.append("找不到 " + "、".join(sorted(missing)) + " 的收盤價")
    if currencies:
        try:
            rates = rates if rates is not None else fetch_fx_rates()
        except Exception as exc:  # noqa: BLE001
            rates = None
            res.errors.append(f"匯率下載失敗：{exc}")
        if rates:
            table, date = rates
            for cur in sorted(currencies):
                if cur in table:
                    drop_newer(FxRate, FxRate.currency, cur, date)
                    fx.set_rate(db, user_id, cur, date, str(table[cur]))
                    res.fx.append(f"{cur} {table[cur]}")
    return res


# ---------------------------------------------------------------- 月底收盤價（資產負債表用）
# 過完的月份要用「那個月最後一個交易日的收盤價」計算市值，不能跟著現在的股價浮動。
# 每檔持有中的股票、每個過完的月份抓一次存成股價紀錄（日期＝當月最後交易日），之後就不再抓。

TWSE_MONTH_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={y:04d}{m:02d}01&stockNo={code}&response=json"
TPEX_MONTH_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code={code}&date={y:04d}/{m:02d}/01&response=json"
MONTH_FETCH_DELAY = 3.0  # 證交所有流量限制（太快會被暫時封鎖）


def _last_close(rows, close_idx: int) -> tuple[Decimal, dt.date] | None:
    for row in reversed(rows or []):
        price = _num(row[close_idx]) if len(row) > close_idx else None
        day = _roc_date(str(row[0]).replace("/", "").replace("＊", ""))
        if price and day:
            return price, day
    return None


def fetch_month_close(code: str, year: int, month: int) -> tuple[Decimal, dt.date] | None:
    """某檔股票某個月最後一個交易日的收盤價（上市找不到再找上櫃）。"""
    try:
        data = _get_json(TWSE_MONTH_URL.format(y=year, m=month, code=code))
        if data.get("stat") == "OK":
            fields = data.get("fields") or []
            found = _last_close(data.get("data"), fields.index("收盤價") if "收盤價" in fields else 6)
            if found:
                return found
    except Exception as exc:  # noqa: BLE001
        log.warning("下載 %s %d/%02d 上市收盤價失敗：%s", code, year, month, exc)
    time.sleep(MONTH_FETCH_DELAY)
    try:
        data = _get_json(TPEX_MONTH_URL.format(y=year, m=month, code=code))
        for table in data.get("tables") or []:
            found = _last_close(table.get("data"), 6)
            if found:
                return found
    except Exception as exc:  # noqa: BLE001
        log.warning("下載 %s %d/%02d 上櫃收盤價失敗：%s", code, year, month, exc)
    return None


def _month_end(y: int, m: int) -> dt.date:
    return dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)


def _has_month_end_price(db: Session, user_id: int, symbol: str, end: dt.date) -> bool:
    """這個月底附近已經有股價紀錄了（月底遇到週末、連假時最後交易日會早幾天；1、2 月有春節）。"""
    from app.models import StockPrice

    window = 16 if end.month in (1, 2) else 4
    return db.scalar(
        select(StockPrice.id).where(StockPrice.user_id == user_id, StockPrice.symbol == symbol,
                                    StockPrice.date > end - dt.timedelta(days=window), StockPrice.date <= end)
    ) is not None


def missing_month_ends(db: Session, user_id: int, today: dt.date | None = None) -> list[tuple[str, int, int]]:
    """還沒有月底收盤價的（代號, 年, 月）：只看過完的月份、月底當時還持有的股票。"""
    from app.services import stocks

    today = today or dt.date.today()
    trades = stocks.list_trades(db, user_id, managed=None)
    if not trades:
        return []
    out = []
    y, m = trades[0].date.year, trades[0].date.month
    i, book = 0, stocks.Book()
    while _month_end(y, m) < today:
        end = _month_end(y, m)
        while i < len(trades) and trades[i].date <= end:
            book.apply(trades[i])
            i += 1
        held = sorted({h.symbol for h in book.holdings.values() if h.shares > 0})
        out += [(s, y, m) for s in held if not _has_month_end_price(db, user_id, s, end)]
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


class _FetchError(Exception):
    pass


def fetch_market_close(day: dt.date) -> dict[str, Decimal] | None:
    """證交所某一天全部上市股票的收盤價；那天沒開盤回傳 None，連線失敗丟 _FetchError。"""
    try:
        data = _get_json(TWSE_DAILY_URL.format(date=day.strftime("%Y%m%d")))
    except Exception as exc:  # noqa: BLE001
        raise _FetchError(str(exc)) from exc
    if data.get("stat") != "OK":
        return None
    out = {}
    for table in data.get("tables", []):
        fields = table.get("fields") or []
        if "證券代號" not in fields or "收盤價" not in fields:
            continue
        ci, pi = fields.index("證券代號"), fields.index("收盤價")
        for row in table.get("data", []):
            price = _num(row[pi]) if len(row) > pi else None
            if price:
                out[str(row[ci]).strip().upper()] = price
    return out or None


def month_market_close(year: int, month: int) -> tuple[dict[str, Decimal], dt.date] | None:
    """某個月最後一個交易日的全市場收盤價：從月底往前找（跳過週末），最多找到 16 天前。"""
    end = _month_end(year, month)
    for back in range(16):
        day = end - dt.timedelta(days=back)
        if day.weekday() >= 5:
            continue
        prices = fetch_market_close(day)
        time.sleep(MONTH_FETCH_DELAY)
        if prices:
            return prices, day
    return None


def backfill_month_ends(db: Session, user_id: int, today: dt.date | None = None, limit: int | None = None) -> int:
    """補抓過完月份的月底收盤價，回傳補了幾筆。
    每個月抓一次證交所全市場收盤價；不在裡面的（上櫃等）才逐檔查。抓不到的（例如已下市）就跳過。"""
    from app.config import get_settings
    from app.services import stocks

    if get_settings().demo_mode:
        return 0
    by_month: dict[tuple[int, int], list[str]] = defaultdict(list)
    foreign = stocks.currency_of(db, user_id)
    n = 0
    for symbol, y, m in missing_month_ends(db, user_id, today):
        if symbol not in foreign:
            by_month[(y, m)].append(symbol)
            continue
        try:  # 美股、日股：逐檔向 Yahoo 查那個月最後一個交易日
            one = fetch_foreign_month_close(symbol, y, m)
        except Exception as exc:  # noqa: BLE001
            log.warning("下載 %s %d/%02d 月底收盤價失敗：%s", symbol, y, m, exc)
            continue
        time.sleep(MONTH_FETCH_DELAY)
        if one:
            stocks.set_price(db, user_id, symbol, one[1], str(one[0]))
            n += 1
    for k, ((y, m), symbols) in enumerate(sorted(by_month.items())):
        if limit is not None and k >= limit:
            break
        try:
            found = month_market_close(y, m)
        except _FetchError as exc:
            log.warning("下載 %d/%02d 月底收盤行情失敗：%s", y, m, exc)
            continue
        for symbol in symbols:
            if found and symbol in found[0]:
                stocks.set_price(db, user_id, symbol, found[1], str(found[0][symbol]))
                n += 1
                continue
            one = fetch_month_close(symbol, y, m)
            time.sleep(MONTH_FETCH_DELAY)
            if one:
                stocks.set_price(db, user_id, symbol, one[1], str(one[0]))
                n += 1
    return n


def update_all(db: Session) -> None:
    from app.models import User

    users = list(db.scalars(select(User).where(User.is_admin.is_(False))))
    if not users:
        return
    try:
        prices = fetch_stock_prices()
    except Exception:  # noqa: BLE001
        prices = {}
    try:
        rates = fetch_fx_rates()
    except Exception:  # noqa: BLE001
        rates = None
    for u in users:
        try:
            r = update_user(db, u.id, prices, rates)
            log.info("自動更新行情（%s）：%s", u.username, r.message)
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("自動更新行情失敗")


# ---------------------------------------------------------------- 每天自動更新

UPDATE_AFTER = dt.time(15, 0)  # 台股 13:30 收盤，公開資料大約 14:30 後才有


def start_scheduler(session_maker) -> threading.Thread:
    """背景執行緒：每個工作天 15:00 後更新一次（伺服器啟動時如果已經過了，也會補一次）。"""

    def loop():
        last = None
        while True:
            try:
                now = dt.datetime.now()
                if now.time() >= UPDATE_AFTER and last != now.date():
                    with session_maker() as db:
                        update_all(db)
                    last = now.date()
            except Exception:  # noqa: BLE001
                log.exception("自動更新行情排程發生錯誤，稍後重試")
            time.sleep(30 * 60)

    t = threading.Thread(target=loop, name="market-update", daemon=True)
    t.start()
    return t
