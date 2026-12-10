"""示範資料：產生最近六個月看起來像真的收支（含外幣、股票、質押、不動產、貸款），方便看整體效果。

示範資料一律放在獨立的資料庫（./start.sh --demo 使用 data/demo.db），
不會寫進你真正的資料庫；不要了就直接刪掉 data/demo.db。
"""

from __future__ import annotations

import datetime as dt
import random
from decimal import Decimal
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models import Account, AccountType, CategoryKind, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError

DEMO_USERNAME = "demo"
DEMO_PASSWORD = "demo1234"


@dataclass
class DemoStats:
    accounts: int = 0
    transactions: int = 0


# ---------------------------------------------------------------- 產生


def _pick_category(db: Session, user_id: int, kind: str, name: str) -> int:
    """依名稱找分類；你改過名或刪掉了，就用同種類的「其他」或第一個分類。"""
    cats = category_svc.list_categories(db, user_id, kind, active_only=True)
    tops = [c for c in cats if c.parent_id is None]
    for wanted in (name, "其他", "其他收入"):
        for c in tops:
            if c.name == wanted:
                return c.id
    if tops:
        return tops[0].id
    return category_svc.get_or_create_path(db, user_id, kind, "其他").id


def generate(db: Session, user_id: int, today: dt.date | None = None, seed: int = 7) -> DemoStats:
    if account_svc.list_accounts(db, user_id):
        raise ServiceError("這個使用者已經有帳戶了；示範資料只產生在全新的示範資料庫裡")

    today = today or dt.date.today()
    rng = random.Random(seed)
    # 六個月：從五個月前的月初到今天
    sy, sm = today.year, today.month - 5
    if sm < 1:
        sy, sm = sy - 1, sm + 12
    start = dt.date(sy, sm, 1)
    stats = DemoStats()

    def account(name, type_, opening, **kw) -> Account:
        acc = account_svc.create(
            db, user_id, name, type_,
            opening_balance=opening, opening_date=start, commit=False, **kw,
        )
        stats.accounts += 1
        return acc

    cash = account("現金", AccountType.CASH, 2_500, track_balance=False)  # 不追蹤餘額：提款就當作花掉
    bank = account("台新 Richart", AccountType.BANK, 520_000, institution="台新銀行", use_fx=True,
                   use_stock=True, stock_fee_discount="0.6")
    linepay = account("LINE Pay", AccountType.STORED_VALUE, 300, track_balance=False)
    savings = account("郵局", AccountType.BANK, 180_000, institution="中華郵政")
    card = account(
        "玉山 Pi 卡", AccountType.CREDIT_CARD, 0, institution="玉山銀行",
        statement_day=15, due_day=3, default_payment_account_id=bank.id,
    )

    E, I = CategoryKind.EXPENSE, CategoryKind.INCOME
    cat = {
        name: _pick_category(db, user_id, kind, name)
        for kind, name in [
            (E, "飲食"), (E, "交通"), (E, "購物"), (E, "居住"), (E, "娛樂"), (E, "醫療"),
            (E, "保險"), (E, "家庭"), (E, "學習"),
            (I, "薪資"), (I, "獎金"), (I, "投資收益"),
        ]
    }

    balance = {cash.id: 2_500, linepay.id: 300}
    card_unbilled = 0
    card_statement = 0

    def add(date, type_, amount, acc, category=None, to=None, note=""):
        nonlocal card_unbilled
        tx_svc.create(
            db, user_id, date=date, type_=type_, amount=amount, account_id=acc.id,
            to_account_id=to.id if to else None,
            category_id=cat[category] if category else None,
            note=note, commit=False,
        )
        stats.transactions += 1
        if acc.id in balance:
            balance[acc.id] += amount if type_ == TxType.INCOME else -amount
        if to is not None and to.id in balance:
            balance[to.id] += amount
        if acc.id == card.id and type_ == TxType.EXPENSE:
            card_unbilled += amount

    def spend(date, category, lo, hi, note, payers, step=5):
        amount = rng.randrange(lo, hi + 1, step)
        payer = rng.choice(payers)
        if payer.id in balance and balance[payer.id] < amount:
            payer = card
        add(date, TxType.EXPENSE, amount, payer, category, note=note)

    day = start
    while day <= today:
        d = day.day
        weekday = day.weekday() < 5

        # ---- 每月固定
        if d == 3 and card_statement:
            add(day, TxType.TRANSFER, card_statement, bank, to=card, note="繳信用卡費")
            card_statement = 0
        if d == 5:
            add(day, TxType.INCOME, 52_000, bank, "薪資", note=f"{day.month} 月薪資")
        if d == 10:
            add(day, TxType.EXPENSE, 599, card, "居住", note="電信費")
        if d == 15:
            card_statement += card_unbilled
            card_unbilled = 0
        if d == 7:
            add(day, TxType.TRANSFER, 10_000, bank, to=savings, note="每月存款")
        if d == 12 and day.month % 2 == 0:
            add(day, TxType.EXPENSE, rng.randrange(1_200, 2_400, 10), bank, "居住", note="電費（兩個月）")
        if d == 14 and day.month % 2 == 1:
            add(day, TxType.EXPENSE, rng.randrange(300, 600, 10), bank, "居住", note="水費（兩個月）")
        if d == 18:
            add(day, TxType.EXPENSE, 390, card, "娛樂", note="Netflix")
        if d == 22 and day.month in (6, 12):
            add(day, TxType.INCOME, rng.randrange(400, 900), savings, "投資收益", note="郵局利息")
        if d == 20:
            add(day, TxType.EXPENSE, 6_000, bank, "家庭", note="給家裡")
        if d == 21:
            add(day, TxType.INCOME, rng.randrange(12, 45), bank, "投資收益", note="活存利息")
        if d == 25:
            add(day, TxType.EXPENSE, 2_000, bank, "保險", note="壽險")
        if (day.year * 12 + day.month) - (start.year * 12 + start.month) == 1 and d == 12:
            add(day, TxType.INCOME, 15_000, bank, "獎金", note="績效獎金")

        # ---- 現金和 LINE Pay 不夠時補錢
        if balance[cash.id] < 600:
            add(day, TxType.TRANSFER, 3_000, bank, to=cash, note="ATM 提款")
        if balance[linepay.id] < 200:
            add(day, TxType.TRANSFER, 1_000, bank, to=linepay, note="LINE Pay 儲值")

        # ---- 日常花費
        if rng.random() < 0.6:
            spend(day, "飲食", 45, 90, rng.choice(["蛋餅豆漿", "飯糰", "三明治", "燒餅油條"]), [cash, linepay])
        if rng.random() < 0.9:
            spend(day, "飲食", 90, 160, rng.choice(["便當", "牛肉麵", "自助餐", "滷肉飯"]), [cash, card, linepay])
        if rng.random() < 0.8:
            spend(day, "飲食", 120, 380, rng.choice(["火鍋", "義大利麵", "拉麵", "水餃", "夜市"]), [card, cash])
        if rng.random() < 0.4:
            spend(day, "飲食", 55, 150, rng.choice(["拿鐵", "美式咖啡", "手搖飲"]), [linepay, card])
        if weekday:
            spend(day, "交通", 25, 35, "捷運", [linepay])
        if day.weekday() == 5 and rng.random() < 0.7:
            spend(day, "交通", 900, 1_400, "加油", [card], step=10)
        if rng.random() < 0.08:
            spend(day, "購物", 300, 2_500, rng.choice(["衣服", "日用品", "網購", "3C 配件"]), [card], step=10)
        if rng.random() < 0.06:
            spend(day, "娛樂", 280, 800, rng.choice(["電影", "KTV", "展覽"]), [card, cash], step=10)
        if rng.random() < 0.03:
            spend(day, "醫療", 150, 500, "看診", [cash], step=10)
        if rng.random() < 0.02:
            spend(day, "學習", 300, 1_200, rng.choice(["書", "線上課程"]), [card], step=10)

        day += dt.timedelta(days=1)

    db.commit()

    # ---- 外匯：每月分批買美元、一次日本旅遊買日圓、一次賣美元換回台幣、每月美元利息
    from app.services import fx

    def exchange(date, from_cur, from_amt, to_cur, to_amt, note=""):
        if date > today:
            return
        fx.create(db, user_id, kind="exchange", date=date, form="spot", from_currency=from_cur,
                  from_amount=str(from_amt), to_currency=to_cur, to_amount=str(to_amt), rate="",
                  account_id=bank.id, note=note)
        stats.transactions += 1

    def month_start(i):
        y, m = start.year, start.month + i
        return dt.date(y + (m - 1) // 12, (m - 1) % 12 + 1, 1)

    def month_end(i):
        return month_start(i + 1) - dt.timedelta(days=1)

    usd_rate = [Decimal("31.8"), Decimal("31.2"), Decimal("30.6"), Decimal("30.9"), Decimal("31.6"), Decimal("32.1")]
    for i in range(6):
        rate = usd_rate[i] + Decimal(rng.randrange(-15, 15)) / 100
        exchange(month_start(i) + dt.timedelta(days=4), "TWD", int((500 * rate).quantize(Decimal("1"))),
                 "USD", 500, "定期買美元")
    exchange(month_start(1) + dt.timedelta(days=19), "TWD", 10_060, "JPY", 50_000, "日本旅遊")
    exchange(month_start(4) + dt.timedelta(days=16), "USD", 600, "TWD", int(600 * usd_rate[4]), "換回台幣")
    for i in range(6):
        last = month_end(i)
        if last <= today and fx.build_book(fx.list_trades(db, user_id, last)).get("USD", "spot").qty > 0:
            fx.create(db, user_id, kind="interest", date=last, form="spot", from_currency="",
                      from_amount="", to_currency="USD", to_amount=str(Decimal(rng.randrange(80, 400)) / 100),
                      rate="", account_id=None, note="活存利息")
            stats.transactions += 1
        if last <= today:
            fx.set_rate(db, user_id, "USD", last, str(usd_rate[i]))
            fx.set_rate(db, user_id, "JPY", last, str(Decimal("0.2085") + Decimal(i - 3) / 1000))

    # ---- 股票：台積電、0050 單筆，00878 每月定期定額；配息；每月底更新股價
    from app.services import stocks

    def stock(date, kind, symbol, name, shares=0, price="", amount=""):
        if date > today:
            return
        stocks.create(db, user_id, kind=kind, date=date, account_id=bank.id, symbol=symbol, name=name,
                      shares=str(shares), price=str(price), fee="", tax="", amount=str(amount), note="")
        stats.transactions += 1

    prices = {
        "2330": ["1010", "985", "1040", "1065", "1050", "1085"],
        "0050": ["185.3", "182.1", "190.4", "196.8", "194.2", "199.6"],
        "00878": ["21.8", "21.5", "22.1", "22.4", "22.0", "22.6"],
    }
    names = {"2330": "台積電", "0050": "元大台灣50", "00878": "國泰永續高股息"}
    stock(month_start(0) + dt.timedelta(days=8), "buy", "2330", names["2330"], 100, prices["2330"][0])
    stock(month_start(0) + dt.timedelta(days=11), "buy", "0050", names["0050"], 1000, prices["0050"][0])
    stock(month_start(1) + dt.timedelta(days=9), "buy", "2330", names["2330"], 50, prices["2330"][1])
    stock(month_start(3) + dt.timedelta(days=9), "sell", "0050", names["0050"], 400, prices["0050"][3])
    for i in range(6):
        stock(month_start(i) + dt.timedelta(days=5), "buy", "00878", names["00878"], 200, prices["00878"][i])
    stock(month_start(2) + dt.timedelta(days=14), "cash_dividend", "2330", names["2330"], amount="675")
    stock(month_start(5) + dt.timedelta(days=14), "cash_dividend", "2330", names["2330"], amount="750")
    stock(month_start(4) + dt.timedelta(days=20), "cash_dividend", "0050", names["0050"], amount="1200")
    stock(month_start(2) + dt.timedelta(days=18), "cash_dividend", "00878", names["00878"], amount="216")
    stock(month_start(5) + dt.timedelta(days=18), "cash_dividend", "00878", names["00878"], amount="480")
    # ---- 手續費折讓：券商每月 13 號左右退回上個月的部分手續費
    from app.services import stock_rebates

    for i, amt in ((1, 42), (2, 18), (3, 35), (4, 27), (5, 31)):
        d = month_start(i) + dt.timedelta(days=12)
        if d <= today:
            stock_rebates.create(db, user_id, account_id=bank.id, date=d, amount=str(amt))
            stats.transactions += 1
    for i in range(6):
        d = min(month_end(i), today)
        for sym, ps in prices.items():
            if stocks.list_trades(db, user_id, d) and any(t.symbol == sym for t in stocks.list_trades(db, user_id, d)):
                stocks.set_price(db, user_id, sym, d, ps[i])

    # ---- 股票質押：拿 2330 的 100 股借 50,000，每月付息、還一次本金，最後一鍵解除
    from app.services import pledges

    pledge_day = month_start(1) + dt.timedelta(days=14)
    if pledge_day <= today:
        pl = pledges.create(db, user_id, date=pledge_day, account_id=bank.id, symbol="2330", shares="100",
                            principal="50000", loan_account_id=bank.id, rate="2.5", lender="玉山證券")
        stats.transactions += 1
        close_day = pledge_day + dt.timedelta(days=120)
        repay_day = pledge_day + dt.timedelta(days=50)
        d = pledge_day + dt.timedelta(days=30)
        while d <= today and d < close_day:
            amt = "103" if d < repay_day else "62"
            pledges.add_event(db, user_id, pl.id, kind="interest", date=d, amount=amt,
                              account_id=bank.id, note="月付利息")
            stats.transactions += 1
            d += dt.timedelta(days=30)
        if repay_day <= today:
            pledges.add_event(db, user_id, pl.id, kind="repay", date=repay_day, amount="20000",
                              account_id=bank.id, note="部分還款")
            stats.transactions += 1
        if close_day <= today:
            pledges.close_out(db, user_id, pl.id, date=close_day, account_id=bank.id, interest="40",
                              note="還清解除")
            stats.transactions += 1

    # ---- 不動產與貸款：記帳前就有的房子和房貸、一筆新的信貸、借給朋友的錢
    from app.services import loans, properties

    home = properties.create(db, user_id, name="自住房屋", kind="home", address="",
                             date=dt.date(today.year - 6, 3, 15), price="6200000", costs="180000",
                             pay_account_id="", note="")
    properties.set_value(db, user_id, home.id, date=dt.date(today.year - 2, 6, 1), value="6500000", note="實價登錄")
    properties.set_value(db, user_id, home.id, date=start, value="6900000", note="銀行鑑價")
    if month_start(3) <= today:
        properties.set_value(db, user_id, home.id, date=month_start(3), value="7050000", note="實價登錄（同社區）")
    mortgage = loans.create(
        db, user_id, kind="mortgage", direction="borrow", name="房貸", counterparty="第一銀行",
        date=dt.date(today.year - 6, 3, 15), principal="4800000", paid_before="1050000", rate="2.185",
        term_months="360", grace_months="0", method="annuity", pay_day="1", account_id="",
        pay_account_id=bank.id, property_id=home.id, note="",
    )
    credit = loans.create(
        db, user_id, kind="credit", direction="borrow", name="裝潢信貸", counterparty="國泰世華",
        date=start + dt.timedelta(days=6), principal="300000", paid_before="", rate="3.2",
        term_months="84", grace_months="", method="annuity", pay_day="6", account_id=bank.id,
        pay_account_id=bank.id, property_id="", note="",
    )
    friend = loans.create(
        db, user_id, kind="personal", direction="lend", name="借小明", counterparty="小明",
        date=start + dt.timedelta(days=25), principal="20000", paid_before="", rate="", term_months="",
        grace_months="", method="free", pay_day="", account_id=bank.id, pay_account_id=bank.id,
        property_id="", note="說好分期還",
    )
    stats.transactions += 2

    def pay_monthly(loan, day_of_month):
        m = start
        while True:
            d = m.replace(day=day_of_month)
            if d > today:
                break
            if d > loan.date:
                st = loans.state_of(loan, d)
                principal, interest = st.next_split()
                loans.add_payment(db, user_id, loan.id, date=d, principal=principal or 0, interest=interest,
                                  account_id=bank.id)
                stats.transactions += 1
            m = (m.replace(day=28) + dt.timedelta(days=4)).replace(day=1)

    pay_monthly(mortgage, 1)
    pay_monthly(credit, 6)
    for offset in (55, 85, 115, 145):
        d = start + dt.timedelta(days=offset)
        if d <= today:
            loans.add_payment(db, user_id, friend.id, date=d, principal="4000", account_id=bank.id,
                              note="分期還款")
            stats.transactions += 1

    # ---- 固定收支：上面每月記的那幾筆，之後交給固定收支（從明天起）
    from app.services import recurring

    tomorrow = today + dt.timedelta(days=1)
    for name, type_, amount, acc, to, category, day, auto in [
        ("薪資", TxType.INCOME, 52_000, bank, None, "薪資", 5, False),
        ("每月存款", TxType.TRANSFER, 10_000, bank, savings, None, 7, True),
        ("電信費", TxType.EXPENSE, 599, card, None, "居住", 10, True),
        ("Netflix", TxType.EXPENSE, 390, card, None, "娛樂", 18, True),
        ("給家裡", TxType.EXPENSE, 6_000, bank, None, "家庭", 20, False),
        ("壽險", TxType.EXPENSE, 2_000, bank, None, "保險", 25, True),
    ]:
        recurring.create(db, user_id, name=name, type_=type_, amount=amount, account_id=acc.id,
                         to_account_id=to.id if to else None, category_id=cat[category] if category else None,
                         day=day, start_date=tomorrow, end_date=None, auto=auto, note="")

    if today > month_end(4):
        fx.set_rate(db, user_id, "USD", today, "32.15")
        fx.set_rate(db, user_id, "JPY", today, "0.2085")
    return stats
