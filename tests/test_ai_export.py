"""「複製給 AI」：只給比例、報酬率、利率，不能出現金額、股數、帳戶名稱、借貸對象和備註。"""
import datetime as dt
import re

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import ai_export, loans, stocks
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

TODAY = dt.date(2026, 6, 15)


def _setup(db, user):
    broker = account_svc.create(db, user.id, "我的證券戶甲", AccountType.BANK, opening_balance=1_234_567,
                                opening_date=dt.date(2026, 1, 1), use_stock=True)
    for symbol, shares, price in (("2330", 1000, 600), ("0050", 2000, 150)):
        stocks.create(db, user.id, kind="buy", date=dt.date(2026, 2, 1), account_id=broker.id, symbol=symbol,
                      name="", shares=str(shares), price=str(price), fee="", tax="", amount="", note="秘密備註")
    loans.create(db, user.id, kind="credit", direction="borrow", name="跟某某銀行借的", counterparty="某某銀行",
                 date=dt.date(2026, 1, 2), principal="345678", paid_before="", rate="2.3", term_months="84",
                 grace_months="", method="annuity", pay_day="", account_id=broker.id, pay_account_id=broker.id,
                 property_id="", note="")
    return broker


def _no_secrets(text: str):
    for secret in ("我的證券戶甲", "秘密備註", "某某銀行", "跟某某銀行借的"):
        assert secret not in text
    # 不能有實際金額或股數（4 位數以上的數字；股票代號 2330、0050 和日期例外）
    numbers = {n.replace(",", "") for n in re.findall(r"\d[\d,]{3,}", text)}
    assert numbers <= {"2330", "0050", "2026"}, numbers


def test_stocks_text_only_ratios(db, user):
    _setup(db, user)
    text = ai_export.stocks_text(db, user.id, TODAY)
    _no_secrets(text)
    assert "2330" in text and "0050" in text and "ETF 占" in text and "%" in text


def test_balance_text_only_ratios(db, user):
    _setup(db, user)
    text = ai_export.balance_text(db, user.id, TODAY)
    _no_secrets(text)
    assert "負債約占總資產" in text and "信貸，年利率 2.3%" in text


def test_copy_sheet(logged_in, db, user):  # noqa: F811
    _setup(db, user)
    for what in ("stocks", "balance"):
        r = logged_in.get(f"/ai/copy?what={what}", headers={"HX-Request": "true"})
        assert r.status_code == 200 and "data-ai-copy" in r.text
        _no_secrets(r.text.split('name="data"')[1].split("</textarea>")[0])
    assert logged_in.get("/ai/copy?what=nope").status_code == 404


def test_stocks_text_includes_pledges_without_amounts(db, user):
    from app.services import pledges

    broker = _setup(db, user)
    stocks.set_price(db, user.id, "2330", dt.date(2026, 6, 1), "600")
    pledges.create(db, user.id, date=dt.date(2026, 3, 1), account_id=broker.id, symbol="2330", shares="500",
                   principal="150000", loan_account_id=broker.id, rate="2.5", lender="某某銀行")
    text = ai_export.stocks_text(db, user.id, TODAY)
    _no_secrets(text)
    # 500 股 × 600 = 300,000；借 150,000 → 維持率 200%，再跌 35% 到 130%
    assert "質押 50% 的持股，維持率 200%，股價再跌約 35% 會低於 130% 被追繳，年利率 2.5%" in text
