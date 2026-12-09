"""「複製給 AI」：把財務資料整理成去除個資的文字，讓你貼到 AI（例如 Gemini 網頁版）去問。

原則：只給比例、報酬率、利率這類「相對」數字，不給實際金額、股數；
不出現帳號、帳戶名稱、備註、人名、房子名稱。股票代號和公開的股票名稱可以給（那是公開資訊）。
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import LOAN_KIND_LABELS
from app.services import loans as loan_svc
from app.services import reports as report_svc
from app.services import stocks as stock_svc

MARKET_LABEL = {"TWD": "台股", "USD": "美股", "JPY": "日股"}

# 問題範本：key → (標籤, 問題)。問題放在資料後面，你可以再改
QUESTIONS = {
    "stocks": {
        "review": ("檢查配置", "我的股票配置是否太集中？以長期投資來看有哪些風險，要怎麼調整？"),
        "stress": ("壓力測試", "如果股市下跌 30%，依照我的持股，股票部位大概會跌多少？哪幾檔影響最大？"),
        "etf": ("個股還是 ETF", "我的個股和 ETF 比例合理嗎？要不要把部分個股換成大盤 ETF？"),
        "dividend": ("股息或成長", "以我的持股來看，偏向高股息還是成長型？要怎麼平衡比較好？"),
        "pledge": ("質押風險", "我的股票質押維持率安全嗎？如果股市大跌，可能要準備多少資金補繳或還款？要不要降低質押比例？"),
    },
    "balance": {
        "review": ("檢查配置", "依照我的資產配置，現金、股票、不動產、負債的比例合理嗎？要怎麼調整？"),
        "emergency": ("緊急預備金", "我的現金夠不夠當緊急預備金？建議保留幾個月的支出？"),
        "debt": ("還貸款還是投資", "有閒錢的時候，我應該提前還貸款還是拿去投資？請比較利率和預期報酬，並考慮風險。"),
        "stress": ("壓力測試", "如果股市下跌 30%，我的淨值大概會減少多少比例？負債比會變成多少？"),
    },
}

INSTRUCTIONS = (
    "請依照以下原則回答：\n"
    "1. 先指出目前配置的 2～3 個主要風險\n"
    "2. 給具體的調整方向（例如某類比例調到多少）並說明理由\n"
    "3. 資料不足以判斷時，直接說還缺什麼，不要猜\n"
    "4. 用繁體中文、條列回答"
)


def _pct(part, whole) -> str:
    if not whole:
        return "–"
    v = Decimal(part) / Decimal(whole) * 100
    return f"{v:.0f}%" if abs(v) >= 1 else "<1%"


def _signed_pct(v: Decimal | None) -> str:
    return "–" if v is None else f"{v:+.0f}%"


def stocks_text(db: Session, user_id: int, as_of: dt.date | None = None) -> str:
    """持股：各檔占股票部位的比例與未實現報酬率（合併所有自己的交割戶，不含代管）。"""
    ov = stock_svc.overview(db, user_id, as_of)
    names = stock_svc.names(db, user_id)
    value: dict[str, Decimal] = defaultdict(Decimal)
    cost: dict[str, Decimal] = defaultdict(Decimal)
    market: dict[str, str] = {}
    for p in ov.positions:
        s = p.holding.symbol
        value[s] += p.value if p.value is not None else p.holding.cost
        cost[s] += p.holding.cost
        market[s] = p.currency
    total = sum(value.values(), Decimal(0))
    if not total:
        return "目前沒有持股。"
    lines = ["我的股票持股（占股票部位比例／未實現報酬率）："]
    for s in sorted(value, key=lambda s: -value[s]):
        gain = (value[s] - cost[s]) / cost[s] * 100 if cost[s] else None
        kind = "ETF" if s.startswith("00") else "個股"
        label = f"{s} {names.get(s, '')}".strip()
        extra = f"，{MARKET_LABEL.get(market[s], '')}" if market[s] != "TWD" else ""
        lines.append(f"- {label}（{kind}{extra}）：{_pct(value[s], total)}／{_signed_pct(gain)}")
    etf = sum((v for s, v in value.items() if s.startswith("00")), Decimal(0))
    top = max(value.values())
    lines.append("")
    lines.append(f"共 {len(value)} 檔；ETF 占 {_pct(etf, total)}、個股占 {_pct(total - etf, total)}；"
                 f"最大一檔占 {_pct(top, total)}。")
    by_market: dict[str, Decimal] = defaultdict(Decimal)
    for s, v in value.items():
        by_market[market[s]] += v
    if len(by_market) > 1:
        lines.append("市場分布：" + "、".join(f"{MARKET_LABEL.get(m, m)} {_pct(v, total)}" for m, v in by_market.items()))
    all_cost = sum(cost.values(), Decimal(0))
    if all_cost:
        lines.append(f"整體未實現報酬率：{_signed_pct((total - all_cost) / all_cost * 100)}")
    share = _stock_share(db, user_id, as_of)
    if share:
        lines.append(f"股票約占總資產 {share}。")
    shares: dict[str, Decimal] = defaultdict(Decimal)
    for p in ov.positions:
        shares[p.holding.symbol] += p.holding.shares
    lines += _pledge_lines(db, user_id, as_of, total, shares, names)
    return "\n".join(lines)


def _pledge_lines(db: Session, user_id: int, as_of: dt.date | None, stock_value: Decimal,
                  shares: dict[str, Decimal], names: dict[str, str]) -> list[str]:
    """股票質押：質押了多少比例的持股、維持率、利率、跌多少會被追繳（不給借款金額）。"""
    from app.services import pledges

    items = pledges.states(db, user_id, as_of)
    if not items:
        return []
    out = ["", "股票質押（借款拿去用，跌太多會被追繳）："]
    borrowed = Decimal(0)
    for st in items:
        s = st.pledge.symbol
        borrowed += st.principal
        parts = [f"質押 {_pct(st.shares, shares.get(s) or st.shares)} 的持股"]
        r = st.ratio
        if r is not None:
            parts.append(f"維持率 {r:.0f}%")
            if r > pledges.CALL_RATIO:
                parts.append(f"股價再跌約 {(1 - pledges.CALL_RATIO / r) * 100:.0f}% 會低於 {pledges.CALL_RATIO}% 被追繳")
            else:
                parts.append(f"已低於 {pledges.CALL_RATIO}% 追繳線")
        rate = pledges.rate_of(st.pledge)
        if rate:
            parts.append(f"年利率 {rate.normalize()}%")
        out.append(f"- {s} {names.get(s, '')}：".replace(" ：", "：") + "，".join(parts))
    if stock_value:
        out.append(f"質押借款合計約為股票市值的 {_pct(borrowed, stock_value)}。")
    return out


def _stock_share(db: Session, user_id: int, as_of: dt.date | None) -> str | None:
    today = as_of or dt.date.today()
    sheet = report_svc.balance_sheet(db, user_id, today.year, today)
    if not sheet.months or not sheet.total_assets[-1]:
        return None
    stock = next((g.subtotal[-1] for g in sheet.assets if g.label == "股票"), 0)
    return _pct(stock, sheet.total_assets[-1]) if stock else None


def _avg_monthly_expense(db: Session, user_id: int, today: dt.date) -> int:
    """最近 12 個完整月份的平均月支出（不含這個月）。"""
    total, n = 0, 0
    y, m = today.year, today.month
    for _ in range(12):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        r = report_svc.monthly(db, user_id, y, m)
        if r.expense_total or r.income_total:
            total += r.expense_total
            n += 1
    return total // n if n else 0


def balance_text(db: Session, user_id: int, today: dt.date | None = None) -> str:
    """資產負債：各類資產占總資產的比例、負債比、淨值變化、現金可支應幾個月、貸款利率。"""
    today = today or dt.date.today()
    sheet = report_svc.balance_sheet(db, user_id, today.year, today)
    if not sheet.months:
        return "還沒有資產資料。"
    assets, liabilities = sheet.total_assets[-1], sheet.total_liabilities[-1]
    lines = [f"我的資產配置（{sheet.as_of:%Y/%m/%d}，各類占總資產的比例）："]
    for g in sheet.assets:
        if g.subtotal[-1]:
            lines.append(f"- {g.label}：{_pct(g.subtotal[-1], assets)}")
    if liabilities:
        lines.append("")
        lines.append(f"負債約占總資產 {_pct(liabilities, assets)}（負債比）。負債組成：")
        for g in sheet.liabilities:
            if g.subtotal[-1]:
                lines.append(f"- {g.label}：占負債 {_pct(g.subtotal[-1], liabilities)}")
    # 淨值變化：和去年底比
    last_year = report_svc.balance_sheet(db, user_id, today.year - 1, today)
    if last_year.months and last_year.net_worth[-1] > 0:
        change = Decimal(sheet.net_worth[-1] - last_year.net_worth[-1]) / last_year.net_worth[-1] * 100
        lines.append("")
        lines.append(f"淨值和去年底相比：{_signed_pct(change)}")
    # 現金能撐幾個月：現金、銀行存款、電子支付 ÷ 平均月支出
    cash = sum(g.subtotal[-1] for g in sheet.assets if g.label in ("現金", "銀行存款", "電子支付／儲值"))
    expense = _avg_monthly_expense(db, user_id, today)
    if expense > 0:
        lines.append(f"現金與存款約可支應 {cash / expense:.1f} 個月的平均支出。")
    # 貸款：種類、利率、剩幾期、占負債比例（不給名稱、銀行、金額）
    loan_lines = []
    for loan in loan_svc.list_loans(db, user_id):
        if loan.direction != "borrow":
            continue
        st = loan_svc.state_of(loan, today)
        if st.is_closed:
            continue
        left = len(st.schedule()) if loan.term_months else None
        rate = f"年利率 {loan.rate}%" if loan.rate else "利率未填"
        parts = [LOAN_KIND_LABELS.get(loan.kind, "貸款"), rate]
        if left:
            parts.append(f"還剩約 {left} 期")
        if liabilities:
            parts.append(f"占負債 {_pct(st.balance, liabilities)}")
        loan_lines.append("- " + "，".join(parts))
    if loan_lines:
        lines.append("")
        lines.append("貸款明細：")
        lines += loan_lines
    return "\n".join(lines)


def build(db: Session, user_id: int, what: str) -> str:
    if what == "stocks":
        return stocks_text(db, user_id)
    if what == "balance":
        return balance_text(db, user_id)
    raise ValueError(what)
