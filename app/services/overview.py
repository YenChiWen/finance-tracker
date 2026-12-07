"""財務總覽：資產／負債結構（圓餅圖）、各月資產變化（長條圖）、本月支出結構。

圖表直接在伺服器算好座標，模板畫成 SVG，不需要任何前端圖表套件。
"""

import datetime as dt
import math
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.services import reports as report_svc

# 類別色固定 8 色，依「項目」固定配色（不依排名），超過的併入「其他」
MAX_SLICES = 8
OTHER = "其他"

# 資產群組固定的顏色順序：同一個群組在每張圖、每個月都是同一個顏色
ASSET_ORDER = ["現金", "銀行存款", "電子支付／儲值", "外幣", "股票", "不動產", "借出款項", "其他資產"]


@dataclass
class Slice:
    label: str
    value: int
    color: int  # 0..7 → CSS 變數 --series-N
    share: float = 0.0
    path: str = ""
    detail: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class Donut:
    total: int  # 真正的合計（含負數項目）
    slices: list[Slice]
    negatives: list[tuple[str, int]] = field(default_factory=list)  # 負數項目，畫不進圓餅圖，另外列出


@dataclass
class BarSeg:
    label: str
    color: int
    value: int
    x: float
    y: float
    w: float
    h: float


@dataclass
class BarMonth:
    label: str  # 例如 2026/11
    short: str  # x 軸標籤
    x: float
    w: float
    assets: int
    liabilities: int
    net: int
    segs: list[BarSeg]
    net_y: float


@dataclass
class Trend:
    width: int
    height: int
    zero_y: float
    ticks: list[tuple[float, str]]  # (y, 標籤)
    months: list[BarMonth]
    net_path: str
    legend: list[tuple[str, int]]  # (群組, 顏色)
    show_every: int  # x 軸每幾個月標一次


@dataclass
class Overview:
    as_of: dt.date
    months: int
    total_assets: int
    total_liabilities: int
    net_worth: int
    net_change: int | None  # 和區間第一個月比
    assets: Donut
    liabilities: Donut
    trend: Trend | None
    expense: Donut
    expense_month: tuple[int, int]


# ---------------------------------------------------------------- 幾何


def _arc(cx: float, cy: float, r: float, inner: float, start: float, end: float) -> str:
    """甜甜圈的一段（角度以 0..1 表示，從 12 點鐘方向順時針）。"""
    if end - start >= 0.9999:  # 整圈：分成兩半畫，SVG 的弧不能畫完整一圈
        return _arc(cx, cy, r, inner, start, start + 0.5) + " " + _arc(cx, cy, r, inner, start + 0.5, end)

    def pt(rad: float, t: float) -> tuple[float, float]:
        a = 2 * math.pi * t - math.pi / 2
        return cx + rad * math.cos(a), cy + rad * math.sin(a)

    large = 1 if end - start > 0.5 else 0
    x0, y0 = pt(r, start)
    x1, y1 = pt(r, end)
    x2, y2 = pt(inner, end)
    x3, y3 = pt(inner, start)
    return (f"M{x0:.2f},{y0:.2f} A{r},{r} 0 {large} 1 {x1:.2f},{y1:.2f} "
            f"L{x2:.2f},{y2:.2f} A{inner},{inner} 0 {large} 0 {x3:.2f},{y3:.2f} Z")


def _donut(items: list[tuple[str, int, list[tuple[str, int]]]], colors: dict[str, int] | None = None) -> Donut:
    """items: (標籤, 金額, 明細)。只畫正數；超過 8 項時最小的併成「其他」。"""
    real_total = sum(i[1] for i in items)
    negatives = [(i[0], i[1]) for i in items if i[1] < 0]
    items = [i for i in items if i[1] > 0]
    items.sort(key=lambda i: -i[1])
    if len(items) > MAX_SLICES:
        rest = items[MAX_SLICES - 1:]
        items = items[: MAX_SLICES - 1] + [(OTHER, sum(i[1] for i in rest), [(i[0], i[1]) for i in rest])]
    total = sum(i[1] for i in items)
    slices, pos = [], 0.0
    for idx, (label, value, detail) in enumerate(items):
        share = value / total if total else 0
        color = colors.get(label, idx) if colors else idx
        s = Slice(label, value, color % MAX_SLICES, share, detail=detail)
        # 每段之間留一點空隙
        gap = 0.004 if len(items) > 1 else 0
        s.path = _arc(100, 100, 92, 58, pos + gap / 2, pos + share - gap / 2)
        pos += share
        slices.append(s)
    return Donut(real_total, slices, negatives)


def _nice_step(span: float) -> float:
    raw = span / 4 or 1
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def _money_short(v: float) -> str:
    a = abs(v)
    if a >= 100_000_000:
        s = f"{v / 100_000_000:.1f}".rstrip("0").rstrip(".") + " 億"
    elif a >= 10_000:
        s = f"{v / 10_000:,.0f} 萬"
    else:
        s = f"{v:,.0f}"
    return s


def _trend(points: list[tuple[dt.date, dict[str, int], int]]) -> Trend | None:
    """points: (月底, {資產群組: 金額}, 負債合計)。資產往上疊、負債往下，淨值畫成折線（同一個軸）。"""
    if not points:
        return None
    groups = [g for g in ASSET_ORDER if any(p[1].get(g, 0) > 0 for p in points)]
    groups += sorted({g for p in points for g, v in p[1].items() if v > 0 and g not in groups})
    colors = {g: i % MAX_SLICES for i, g in enumerate(groups)}

    top = max(sum(v for v in p[1].values() if v > 0) for p in points)
    bottom = max(p[2] for p in points)
    top = max(top, max(sum(p[1].values()) - p[2] for p in points), 1)
    step = _nice_step(top + bottom)
    hi = math.ceil(top / step) * step
    lo = math.ceil(bottom / step) * step if bottom > 0 else 0

    W, H, left, right, pad_t, pad_b = 720, 300, 64, 12, 12, 28
    plot_h = H - pad_t - pad_b
    scale = plot_h / (hi + lo)
    zero_y = pad_t + hi * scale

    def y(v: float) -> float:
        return zero_y - v * scale

    ticks = []
    v = -lo
    while v <= hi + 1e-6:
        ticks.append((y(v), _money_short(v)))
        v += step

    n = len(points)
    slot = (W - left - right) / n
    bw = max(min(slot * 0.62, 40), 3)
    months, net_pts = [], []
    for i, (d, by_group, liab) in enumerate(points):
        x = left + slot * i + (slot - bw) / 2
        segs, acc = [], 0
        for g in groups:
            val = by_group.get(g, 0)
            if val <= 0:
                continue
            segs.append(BarSeg(g, colors[g], val, x, y(acc + val), bw, val * scale))
            acc += val
        if liab:
            segs.append(BarSeg("負債", -1, -liab, x, zero_y, bw, liab * scale))
        net = sum(by_group.values()) - liab
        cx = x + bw / 2
        net_pts.append((cx, y(net)))
        months.append(BarMonth(f"{d.year}/{d.month}", f"{d.month}月" if d.month != 1 else f"{d.year}",
                               x, bw, sum(by_group.values()), liab, net, segs, y(net)))
    net_path = "M" + " L".join(f"{x:.1f},{yy:.1f}" for x, yy in net_pts)
    show_every = 1 if n <= 12 else 3 if n <= 36 else 6
    return Trend(W, H, zero_y, ticks, months, net_path, [(g, colors[g]) for g in groups], show_every)


# ---------------------------------------------------------------- 資料


def _month_ends(today: dt.date, months: int) -> list[tuple[int, int]]:
    y, m = today.year, today.month
    out = []
    for _ in range(months):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def build(db: Session, user_id: int, months: int = 12, today: dt.date | None = None) -> Overview:
    today = today or dt.date.today()
    wanted = _month_ends(today, months)
    sheets = {y: report_svc.balance_sheet(db, user_id, y, today) for y in sorted({y for y, _ in wanted})}

    points = []
    for y, m in wanted:
        bs = sheets[y]
        if m not in bs.months:
            continue
        i = bs.months.index(m)
        if not bs.has_data[i]:
            continue
        by_group: dict[str, int] = {}
        for g in bs.assets:
            by_group[g.label] = by_group.get(g.label, 0) + g.subtotal[i]
        points.append((dt.date(y, m, 1), by_group, bs.total_liabilities[i]))

    # 結構：最新一個月
    latest = sheets[today.year]
    if latest.months and latest.has_data[-1]:
        i = -1
        asset_items = [(g.label, g.subtotal[i], [(l.label, l.values[i] or 0) for l in g.accounts])
                       for g in latest.assets]
        liab_items = [(g.label, g.subtotal[i], [(l.label, l.values[i] or 0) for l in g.accounts])
                      for g in latest.liabilities]
        ta, tl = latest.total_assets[i], latest.total_liabilities[i]
    else:
        asset_items, liab_items, ta, tl = [], [], 0, 0

    # 合併同名群組（不同來源可能用同一個名稱）
    def merged(items):
        out: dict[str, list] = {}
        for label, val, detail in items:
            cur = out.setdefault(label, [label, 0, []])
            cur[1] += val
            cur[2] += detail
        return [tuple(v) for v in out.values()]

    trend = _trend(points)
    asset_colors = dict(trend.legend) if trend else {g: i for i, g in enumerate(ASSET_ORDER)}
    assets = _donut(merged(asset_items), asset_colors)
    liabilities = _donut(merged(liab_items))

    # 本月支出結構（第一層分類）
    rep = report_svc.monthly(db, user_id, today.year, today.month)
    expense = _donut([(l.category.name, l.amount, [(c.category.name, c.amount) for c in l.children])
                      for l in rep.expense_lines])

    net = ta - tl
    first_net = sum(points[0][1].values()) - points[0][2] if points else None
    return Overview(
        as_of=today, months=months, total_assets=ta, total_liabilities=tl, net_worth=net,
        net_change=(net - first_net) if first_net is not None and len(points) > 1 else None,
        assets=assets, liabilities=liabilities, trend=trend,
        expense=expense, expense_month=(today.year, today.month),
    )
