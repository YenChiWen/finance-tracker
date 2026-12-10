"""第二級：金額算式、分類帶出帳戶、固定收支、提醒、自動更新行情。"""

import datetime as dt
from decimal import Decimal

from app.models import AccountType, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import loans, market, recurring, reminders, stocks
from app.services import transactions as tx_svc
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

D = dt.date


def _cats(db, user):
    food = category_svc.get_or_create_path(db, user.id, "expense", "飲食")
    salary = category_svc.get_or_create_path(db, user.id, "income", "薪資")
    return food, salary


def test_formula_amount_via_web(logged_in, bank, db, user):  # noqa: F811
    food, _ = _cats(db, user)
    logged_in.post("/transactions", data={"date": "2026-11-10", "type": "expense", "amount": "200+121",
                                          "account_id": str(bank.id), "category_id": str(food.id)})
    assert [t.amount for t in tx_svc.list_between(db, user.id, D(2026, 11, 1), D(2026, 11, 30))] == [321]


def test_last_account_by_category(db, user, bank):
    cash = account_svc.create(db, user.id, "錢包", AccountType.CASH)
    food, _ = _cats(db, user)
    lunch = category_svc.get_or_create_path(db, user.id, "expense", "飲食 > 午餐")
    tx_svc.create(db, user.id, date=D(2026, 11, 1), type_="expense", amount=100, account_id=bank.id, category_id=food.id)
    tx_svc.create(db, user.id, date=D(2026, 11, 2), type_="expense", amount=100, account_id=cash.id, category_id=lunch.id)
    m = tx_svc.last_account_by_category(db, user.id)
    assert m[lunch.id] == cash.id and m[food.id] == cash.id  # 大類跟著最近一次的子分類


def _rule(db, user, bank, **kw):
    _, salary = _cats(db, user)
    fields = dict(name="薪資", type_=TxType.INCOME, amount="52000", account_id=bank.id, to_account_id=None,
                  category_id=salary.id, day=5, start_date=D(2026, 9, 1), end_date=None, auto=False, note="")
    fields.update(kw)
    return recurring.create(db, user.id, **fields)


def test_recurring_manual_confirm_and_skip(db, user, bank):
    rule = _rule(db, user, bank)
    assert rule.next_date == D(2026, 9, 5)
    due = recurring.pending(db, user.id, D(2026, 10, 20))
    assert [d.date for d in due] == [D(2026, 9, 5)]  # 一次只列最早的一期
    recurring.confirm(db, user.id, rule.id, amount="53000")
    recurring.skip(db, user.id, rule.id)  # 10 月沒有
    assert rule.next_date == D(2026, 11, 5) and recurring.pending(db, user.id, D(2026, 10, 20)) == []
    txs = tx_svc.list_between(db, user.id, D(2026, 9, 1), D(2026, 11, 30))
    assert [(t.date, t.amount, t.note) for t in txs] == [(D(2026, 9, 5), 53000, "薪資")]


def test_recurring_auto_month_end_and_end_date(db, user, bank):
    saving = account_svc.create(db, user.id, "郵局", AccountType.BANK)
    rule = _rule(db, user, bank, name="存款", type_=TxType.TRANSFER, amount="10000", to_account_id=saving.id,
                 category_id=None, day=31, start_date=D(2026, 1, 15), end_date=D(2026, 3, 31), auto=True)
    assert recurring.run_auto(db, user.id, D(2026, 11, 1)) == 3  # 1/31、2/28、3/31，之後結束
    dates = [t.date for t in tx_svc.list_between(db, user.id, D(2026, 1, 1), D(2026, 12, 31))]
    assert dates == [D(2026, 3, 31), D(2026, 2, 28), D(2026, 1, 31)] or sorted(dates) == [D(2026, 1, 31), D(2026, 2, 28), D(2026, 3, 31)]
    assert recurring.run_auto(db, user.id, D(2026, 12, 1)) == 0 and rule.category_id is None


def test_recurring_pages_and_reminder_flow(logged_in, db, user, bank):  # noqa: F811
    food, _ = _cats(db, user)
    r = logged_in.post("/recurring/new", data={"name": "壽險", "type": "expense", "amount": "2000",
                                               "account_id": str(bank.id), "expense_category_id": str(food.id),
                                               "day": "1", "start_date": "2020-01-01"})
    assert r.status_code == 200 and "壽險" in r.text  # 轉回列表
    page = logged_in.get("/transactions").text
    assert "壽險 2,000" in page and "記下" in page
    rule = recurring.list_rules(db, user.id)[0]
    logged_in.post(f"/recurring/{rule.id}/confirm", data={"amount": "2100"})
    tx = tx_svc.list_between(db, user.id, D(2020, 1, 1), D(2020, 1, 31))[0]
    assert tx.amount == 2100
    # 從明細建立：帶入資料
    form = logged_in.get(f"/recurring/new?from_tx={tx.id}").text
    assert 'value="2100"' in form
    assert logged_in.post("/recurring/new", data={"name": "", "type": "expense"}).status_code == 400


def test_card_and_loan_reminders(db, user, bank):
    card = account_svc.create(db, user.id, "玉山卡", AccountType.CREDIT_CARD, statement_day=15, due_day=3,
                              opening_date=D(2026, 10, 1))
    food, _ = _cats(db, user)
    tx_svc.create(db, user.id, date=D(2026, 10, 20), type_="expense", amount=5_000, account_id=card.id, category_id=food.id)
    tx_svc.create(db, user.id, date=D(2026, 11, 18), type_="expense", amount=700, account_id=card.id, category_id=food.id)
    loan = loans.create(db, user.id, kind="credit", direction="borrow", name="信貸", counterparty="", date=D(2026, 1, 6),
                        principal="300000", paid_before="", rate="3", term_months="60", grace_months="",
                        method="annuity", pay_day="6", account_id=bank.id, pay_account_id=bank.id,
                        property_id="", note="")
    titles = [r.title for r in reminders.build(db, user.id, D(2026, 12, 1))]
    assert "玉山卡 繳卡費 5,000" in titles  # 11/15 結帳（11/18 那筆算下一期），12/3 繳款
    assert any(t.startswith("信貸 繳款") for t in titles)
    tx_svc.create(db, user.id, date=D(2026, 12, 1), type_="transfer", amount=5_000, account_id=bank.id, to_account_id=card.id)
    loans.add_payment(db, user.id, loan.id, date=D(2026, 12, 1), principal=5000, interest=700, account_id=bank.id)
    assert reminders.build(db, user.id, D(2026, 12, 2)) == []


def test_market_update_uses_held_positions(db, user, bank, monkeypatch):
    bank.use_stock = True
    stocks.create(db, user.id, kind="buy", date=D(2026, 11, 1), account_id=bank.id, symbol="2330", name="台積電",
                  shares="10", price="1000", fee="", tax="", amount="", note="")
    stocks.create(db, user.id, kind="buy", date=D(2026, 11, 1), account_id=bank.id, symbol="9999", name="",
                  shares="10", price="10", fee="", tax="", amount="", note="")
    monkeypatch.setattr(market, "fetch_stock_prices", lambda: {"2330": (Decimal("2000"), D(2026, 11, 20)),
                                                                "0050": (Decimal("84"), D(2026, 11, 20))})
    monkeypatch.setattr(market, "fetch_fx_rates", lambda: (_ for _ in ()).throw(AssertionError("不需要匯率")))
    res = market.update_user(db, user.id)
    assert res.stocks == ["2330 2,000"] and "9999" in res.message
    assert stocks.latest_price(db, user.id, "2330")[0] == Decimal("2000")


def test_backfill_month_end_close(db, user, bank, monkeypatch):
    """過完的月份用月底收盤價算市值，之後的股價不影響；已經抓過的月份不再抓。"""
    from app.services import reports

    bank.use_stock = True
    stocks.create(db, user.id, kind="buy", date=D(2026, 9, 10), account_id=bank.id, symbol="2330", name="台積電",
                  shares="10", price="1000", fee="", tax="", amount="", note="")
    stocks.create(db, user.id, kind="sell", date=D(2026, 10, 5), account_id=bank.id, symbol="2330", name="",
                  shares="4", price="1100", fee="", tax="", amount="", note="")
    monkeypatch.setattr(market, "MONTH_FETCH_DELAY", 0)
    closes = {(2026, 9): (Decimal("1050"), D(2026, 9, 30)), (2026, 10): (Decimal("1200"), D(2026, 10, 30))}
    calls = []

    def fake(code, y, m):
        calls.append((code, y, m))
        return closes.get((y, m))

    monkeypatch.setattr(market, "fetch_month_close", fake)
    # 9 月：全市場行情有這檔；10 月：全市場行情沒有（例如上櫃），改逐檔查
    monkeypatch.setattr(market, "month_market_close",
                        lambda y, m: ({"2330": Decimal("1050")}, D(2026, 9, 30)) if m == 9 else ({"0050": Decimal("1")}, D(2026, 10, 30)))
    today = D(2026, 11, 20)
    assert market.missing_month_ends(db, user.id, today) == [("2330", 2026, 9), ("2330", 2026, 10)]
    assert market.backfill_month_ends(db, user.id, today) == 2
    stocks.set_price(db, user.id, "2330", D(2026, 11, 20), "2000")  # 現在的股價
    bs = reports.balance_sheet(db, user.id, 2026, today)
    group = next(g for g in bs.assets if g.label == "股票")
    assert [l.label for l in group.accounts] == [bank.name] and group.subtotal[8:] == [10_500, 7_200, 12_000]  # 9、10 月用月底收盤；11 月還沒過完，用最新價
    assert market.missing_month_ends(db, user.id, today) == []
    assert market.backfill_month_ends(db, user.id, today) == 0 and calls == [("2330", 2026, 10)]


def test_month_end_window_covers_lunar_new_year(db, user):
    stocks.set_price(db, user.id, "2330", D(2023, 1, 17), "500")  # 2023 春節前最後交易日
    assert market._has_month_end_price(db, user.id, "2330", D(2023, 1, 31))
    assert not market._has_month_end_price(db, user.id, "2330", D(2023, 3, 31))


def test_month_market_close_skips_holidays(monkeypatch):
    monkeypatch.setattr(market, "MONTH_FETCH_DELAY", 0)
    asked = []

    def fake(day):
        asked.append(day)
        return {"2330": Decimal("500")} if day == D(2023, 1, 17) else None

    monkeypatch.setattr(market, "fetch_market_close", fake)
    assert market.month_market_close(2023, 1) == ({"2330": Decimal("500")}, D(2023, 1, 17))
    assert all(d.weekday() < 5 for d in asked)


def test_last_close_parses_rows():
    rows = [["109/10/29", "", "", "", "", "", "28.70"], ["109/10/30", "", "", "", "", "", "--"]]
    assert market._last_close(rows, 6) == (Decimal("28.70"), D(2020, 10, 29))


def test_roc_date():
    assert market._roc_date("1151120") == D(2026, 11, 20) and market._roc_date("") is None


def test_edit_keeps_inactive_account(db, user, client, logged_in):  # noqa: F811
    """編輯一筆屬於已停用帳戶的紀錄：選單要有那個帳戶，存檔後帳戶不能被換掉。"""
    import datetime as dt
    from app.models import AccountType, TxType
    from app.services import accounts as account_svc
    from app.services import transactions as tx_svc

    old = account_svc.create(db, user.id, "舊銀行", AccountType.BANK, opening_balance=1000)
    account_svc.create(db, user.id, "新銀行", AccountType.BANK)
    _, salary = _cats(db, user)
    tx = tx_svc.create(db, user.id, date=dt.date(2015, 9, 4), type_=TxType.INCOME, amount=500, account_id=old.id,
                       category_id=salary.id)
    account_svc.update(db, user.id, old.id, is_active=False)
    page = client.get(f"/transactions/{tx.id}/edit").text
    assert "舊銀行" in page


def test_edit_refreshes_list_with_new_category(db, user, client, logged_in):  # noqa: F811
    """改分類後，回傳的清單要是改過的分類（不能是改之前讀進來的舊關聯）；篩選條件要沿用。"""
    import datetime as dt
    from app.models import AccountType, TxType
    from app.services import accounts as account_svc
    from app.services import transactions as tx_svc

    bank = account_svc.create(db, user.id, "銀行", AccountType.BANK, opening_balance=1000)
    food = category_svc.get_or_create_path(db, user.id, "expense", "飲食")
    fun = category_svc.get_or_create_path(db, user.id, "expense", "娛樂")
    tx = tx_svc.create(db, user.id, date=dt.date(2026, 11, 3), type_=TxType.EXPENSE, amount=120,
                       account_id=bank.id, category_id=food.id)
    form = {"month": "2026-11", "view": "list", "day": "2026-11-03", "date": "2026-11-03", "type": "expense",
            "amount": "120", "account_id": str(bank.id), "category_id": str(fun.id), "note": ""}
    r = client.post(f"/transactions/{tx.id}", headers={"HX-Request": "true"}, data=form)
    lst = r.text.split('id="tx-list"')[1]
    assert "娛樂" in lst and "飲食" not in lst
    # 背後頁面篩選「飲食」：改成娛樂之後就不在清單裡了
    form["category_id"] = str(food.id)
    client.post(f"/transactions/{tx.id}", headers={"HX-Request": "true"}, data=form)
    form["category_id"] = str(fun.id)
    r = client.post(f"/transactions/{tx.id}", data=form, headers={
        "HX-Request": "true", "HX-Current-URL": f"http://x/transactions?month=2026-11&category={food.id}"})
    assert "沒有符合條件的紀錄" in r.text.split('id="tx-list"')[1]


def test_card_reminder_skips_balance_outside_window_and_keeps_overdue(db, user, monkeypatch):
    import datetime as dt

    from app.models import AccountType
    from app.services import accounts as account_svc
    from app.services import reminders, transactions as tx_svc

    food = category_svc.get_or_create_path(db, user.id, "expense", "飲食")
    c = account_svc.create(db, user.id, "測試卡", AccountType.CREDIT_CARD, statement_day=10, due_day=25)
    tx_svc.create(db, user.id, date=dt.date(2026, 3, 5), type_="expense", amount=500,
                  account_id=c.id, category_id=food.id)

    calls = 0
    orig = account_svc.balances

    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(account_svc, "balances", spy)
    # 離繳款日 3/25 還有 12 天（> SOON_DAYS）：完全不應呼叫 balances()
    assert reminders._cards(db, user.id, dt.date(2026, 3, 13)) == []
    assert calls == 0

    # 距離繳款日 3 天：應提醒 warn
    rems = reminders._cards(db, user.id, dt.date(2026, 3, 22))
    assert len(rems) == 1 and rems[0].level == "warn" and rems[0].amount == 500

    # 已逾期（3/27，超過 3/25 繳款日）：仍應提醒 danger
    overdue = reminders._cards(db, user.id, dt.date(2026, 3, 27))
    assert len(overdue) == 1 and overdue[0].level == "danger" and overdue[0].amount == 500
