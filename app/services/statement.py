"""單一帳戶的對帳單：把所有會動到這個帳戶餘額的紀錄（一般交易、股票、換匯、質押、貸款、不動產）
依日期排在一起，附上每筆之後的餘額，看起來就像銀行的存摺明細。"""

import datetime as dt
from dataclasses import dataclass

from app.models import PLEDGE_EVENT_LABELS, STOCK_KIND_LABELS, StockKind, TxType
from app.services import accounts as account_svc
from app.services import transactions as tx_svc


@dataclass
class Entry:
    date: dt.date
    title: str
    sub: str
    amount: int  # 對這個帳戶的影響，正數為存入
    href: str = ""
    sheet: bool = False  # True：用底部面板開啟（hx-get）
    order: int = 0  # 同一天裡的排序
    balance: int = 0  # 這筆之後的餘額


@dataclass
class Statement:
    account: object
    start: dt.date
    end: dt.date
    opening: int  # start 前一天結束時的餘額
    closing: int
    entries: list[Entry]  # 新的在前
    deposits: int
    withdrawals: int


def _tx_entries(db, user_id, acc, start, end) -> list[Entry]:
    out = []
    for t in tx_svc.list_between(db, user_id, start, end, acc.id):
        amount = tx_svc.signed_amount_for(t, acc)
        if t.type == TxType.TRANSFER:
            other = t.to_account if t.account_id == acc.id else t.account
            title = t.note or "轉帳"
            sub = ("轉出到 " if amount < 0 else "從 ") + (other.name if other else "") + ("" if amount < 0 else " 轉入")
        elif t.type == TxType.ADJUSTMENT:
            title, sub = t.note or "價值調整", "價值調整"
        else:
            title = t.note or t.category.name
            sub = t.category.full_name
        url = f"/transactions/{t.id}/edit?month={t.date:%Y-%m}"
        out.append(Entry(t.date, title, sub, amount, url, True, t.id))
    return out


def _stock_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import stocks

    out = []
    for t in stocks.list_trades(db, user_id, end, managed=None):
        if t.cash_to != acc.id or t.date < start or t.kind == StockKind.STOCK_DIVIDEND or t.settles_in_fx:
            continue
        amount = -t.amount if t.kind == StockKind.BUY else t.amount
        label = STOCK_KIND_LABELS.get(t.kind, t.kind)
        detail = f"{stocks.fmt_shares(t.qty)} 股 × {t.price}" if t.kind != StockKind.CASH_DIVIDEND else ""
        out.append(Entry(t.date, f"{label} {t.symbol} {t.name}".strip(), " · ".join(x for x in ("股票", detail, t.note) if x),
                         amount, f"/stocks/{t.id}/edit", True, 10_000_000 + t.id))
    return out


def _fx_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import fx

    out = []
    for t in fx.list_trades(db, user_id, end, with_stocks=False):
        if t.account_id != acc.id or t.date < start:
            continue
        amount = 0
        if t.from_currency == fx.TWD:
            amount -= (t.from_amount or 0) // 100
        if t.to_currency == fx.TWD:
            amount += t.to_amount // 100
        if amount:
            title = f"換匯 {t.from_currency or ''} → {t.to_currency}"
            out.append(Entry(t.date, title, " · ".join(x for x in ("外幣", t.note) if x), amount,
                             f"/fx/{t.id}/edit", True, 20_000_000 + t.id))
    return out


def _subscription_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.models import SubscriptionResult
    from app.services import subscriptions

    out = []
    for s in subscriptions.list_all(db, user_id, account_id=acc.id):
        if s.result == SubscriptionResult.WON:
            continue
        label = f"{s.symbol} {s.name}".strip() or f"{s.count} 檔"
        if start <= s.date <= end:
            out.append(Entry(s.date, f"申購扣款 {label}", "股票申購", -s.deducted, f"/stocks/subscriptions/{s.id}/edit",
                             True, 60_000_000 + s.id))
        if s.refund is not None and s.refund_date and start <= s.refund_date <= end:
            out.append(Entry(s.refund_date, f"申購退款 {label}", "未中籤", s.refund, f"/stocks/subscriptions/{s.id}/edit",
                             True, 61_000_000 + s.id))
    return out


def _rebate_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import stock_rebates

    return [Entry(r.date, "股票手續費折讓", " · ".join(x for x in ("股票", r.note) if x), r.amount,
                  f"/stocks/rebates/{r.id}/edit", True, 62_000_000 + r.id)
            for r in stock_rebates.list_all(db, user_id, managed=None, account_id=acc.id) if start <= r.date <= end]


def _pledge_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import pledges

    out = []
    for p in pledges.list_pledges(db, user_id):
        url = f"/stocks/pledges/{p.id}"
        if p.loan_account_id == acc.id and start <= p.date <= end:
            out.append(Entry(p.date, f"質押借款 {p.symbol}", f"質押 {p.shares:,} 股", p.principal, url, True, 30_000_000 + p.id))
        for e in p.events:
            if e.account_id == acc.id and e.amount and start <= e.date <= end:
                label = PLEDGE_EVENT_LABELS.get(e.kind, e.kind)
                out.append(Entry(e.date, f"質押{label} {p.symbol}", e.note or "股票質押", -e.amount, url, True,
                                 31_000_000 + e.id))
    return out


def _loan_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import loans

    out = []
    for loan in loans.list_loans(db, user_id):
        sign = -1 if loan.is_lend else 1
        url = f"/loans/{loan.id}"
        if loan.account_id == acc.id and start <= loan.date <= end:
            out.append(Entry(loan.date, f"{'借出' if loan.is_lend else '撥款'} {loan.name}", "貸款", sign * loan.principal,
                             url, False, 40_000_000 + loan.id))
        for p in loan.payments:
            if p.account_id == acc.id and start <= p.date <= end:
                parts = [f"本金 {p.principal:,}", f"利息 {p.interest:,}"] + ([f"費用 {p.fee:,}"] if p.fee else [])
                out.append(Entry(p.date, f"{'收回' if loan.is_lend else '繳款'} {loan.name}", " · ".join(parts),
                                 -sign * p.total, url, False, 41_000_000 + p.id))
    return out


def _property_entries(db, user_id, acc, start, end) -> list[Entry]:
    from app.services import properties

    out = []
    for p in properties.list_properties(db, user_id):
        url = f"/properties/{p.id}"
        if p.pay_account_id == acc.id and start <= p.date <= end:
            out.append(Entry(p.date, f"購入 {p.name}", "不動產", -(p.price + p.costs), url, False, 50_000_000 + p.id))
        if p.sold_date and p.sale_account_id == acc.id and start <= p.sold_date <= end:
            out.append(Entry(p.sold_date, f"出售 {p.name}", "不動產", (p.sale_price or 0) - p.sale_costs, url, False,
                             51_000_000 + p.id))
    return out


def statement(db, user_id: int, account_id: int, start: dt.date, end: dt.date) -> Statement:
    acc = account_svc.get(db, user_id, account_id)
    opening = account_svc.balances(db, user_id, start - dt.timedelta(days=1)).get(acc.id, 0)
    entries = []
    for fn in (_tx_entries, _stock_entries, _subscription_entries, _rebate_entries, _fx_entries, _pledge_entries, _loan_entries, _property_entries):
        entries += fn(db, user_id, acc, start, end)
    # 期初日當天才開始的帳戶：期初餘額在那天加進來
    if acc.opening_date and start <= acc.opening_date <= end and acc.opening_balance:
        # balances() 在 start 前一天還不含期初餘額，所以把它當成一筆紀錄
        entries.append(Entry(acc.opening_date, "期初餘額", "開帳", acc.opening_balance, f"/accounts/{acc.id}/edit", False, -1))
    entries.sort(key=lambda e: (e.date, e.order))
    running = opening
    for e in entries:
        running += e.amount
        e.balance = running
    entries.reverse()
    return Statement(
        account=acc, start=start, end=end, opening=opening, closing=running, entries=entries,
        deposits=sum(e.amount for e in entries if e.amount > 0),
        withdrawals=-sum(e.amount for e in entries if e.amount < 0),
    )
