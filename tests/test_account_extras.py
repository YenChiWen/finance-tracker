from app.models import AccountType
from app.services import accounts as account_svc
from app.services import reports as report_svc
from tests.test_web import client, logged_in  # noqa: F401


def test_fixed_fee_saved_and_offered(logged_in, db, user):  # noqa: F811
    r = logged_in.post("/accounts/new", data={"type": "bank", "name": "定額戶", "use_stock": "1",
                                              "stock_fee_discount": "1", "stock_min_fee": "20", "stock_fixed_fee": "1"})
    assert r.status_code in (200, 303)
    acc = next(a for a in account_svc.list_accounts(db, user.id) if a.name == "定額戶")
    assert acc.stock_fixed_fee == 1
    sheet = logged_in.get("/stocks/new", headers={"HX-Request": "true"}).text
    assert 'fixed' in sheet and "data-fixed-fee" in sheet


def test_reorder_changes_balance_sheet_order(logged_in, db, user):  # noqa: F811
    a = account_svc.create(db, user.id, "甲銀行", AccountType.BANK, opening_balance=100)
    b = account_svc.create(db, user.id, "乙銀行", AccountType.BANK, opening_balance=100)
    r = logged_in.post("/accounts/reorder", data={"ids": f"{b.id},{a.id}"})
    assert r.status_code == 204
    names = [x.name for x in account_svc.list_accounts(db, user.id)]
    assert names.index("乙銀行") < names.index("甲銀行")
    bs = report_svc.balance_sheet(db, user.id, 2026)
    labels = [l.label for g in bs.assets for l in g.accounts]
    assert labels.index("乙銀行") < labels.index("甲銀行")
    assert 'data-sortable="/accounts/reorder"' in logged_in.get("/accounts").text


def test_account_statement_includes_stock_and_running_balance(logged_in, db, user):  # noqa: F811
    import datetime as dt

    from app.services import stocks
    from app.services import statement as st_svc
    from app.services import transactions as tx_svc

    acc = account_svc.create(db, user.id, "交割銀行", AccountType.BANK, opening_balance=100_000,
                             opening_date=dt.date(2024, 1, 1), use_stock=True)
    stocks.create(db, user.id, kind="buy", date=dt.date(2024, 2, 5), account_id=acc.id, symbol="2330", name="台積電",
                  shares="100", price="500", fee="20", tax="", amount="", note="")
    cat = next(c for c in __import__("app.services.categories", fromlist=["x"]).list_categories(db, user.id, "expense"))
    tx_svc.create(db, user.id, date=dt.date(2024, 2, 10), type_="expense", amount="1000", account_id=acc.id,
                  category_id=cat.id, note="午餐")
    st = st_svc.statement(db, user.id, acc.id, dt.date(2024, 2, 1), dt.date(2024, 2, 29))
    assert st.opening == 100_000 and st.closing == 100_000 - 50_020 - 1_000
    assert [e.amount for e in st.entries] == [-1_000, -50_020]  # 新的在前
    assert st.entries[0].balance == st.closing and st.entries[1].balance == 49_980
    page = logged_in.get(f"/accounts/{acc.id}/statement?month=2024-02").text
    assert "買進 2330" in page and "午餐" in page and "48,980" in page
    assert f'href="/accounts/{acc.id}/statement"' in logged_in.get("/accounts").text


def test_transactions_search(logged_in, db, user):  # noqa: F811
    import datetime as dt

    from app.services import categories as cat_svc
    from app.services import transactions as tx_svc

    acc = account_svc.create(db, user.id, "錢包", AccountType.CASH, opening_balance=0)
    cat = cat_svc.list_categories(db, user.id, "expense")[0]
    for note in ("全聯 買菜", "停車費"):
        tx_svc.create(db, user.id, date=dt.date(2024, 3, 3), type_="expense", amount="123",
                      account_id=acc.id, category_id=cat.id, note=note)
    page = logged_in.get("/transactions?month=2024-03&q=全聯").text
    assert "全聯 買菜" in page and "停車費" not in page


def test_fx_account_tabs(logged_in, db, user):  # noqa: F811
    import datetime as dt

    from app.services import fx

    a = account_svc.create(db, user.id, "甲行", AccountType.BANK, opening_balance=100_000, use_fx=True)
    b = account_svc.create(db, user.id, "乙行", AccountType.BANK, opening_balance=100_000, use_fx=True)
    for acc, amt in ((a, "1000"), (b, "500")):
        fx.create(db, user.id, kind="exchange", date=dt.date(2024, 1, 5), form="spot", from_currency="TWD",
                  from_amount=str(int(amt) * 30), to_currency="USD", to_amount=amt, rate="30", account_id=acc.id, note="")
    fx.create(db, user.id, kind="interest", date=dt.date(2024, 2, 1), form="spot", from_currency="", from_amount="",
              to_currency="USD", to_amount="5", rate="", account_id=None, note="")
    qty = lambda acc_id: sum(p.holding.qty for p in fx.overview(db, user.id, account_id=acc_id).positions)  # noqa: E731
    assert qty(a.id) + qty(b.id) == qty(None) == 1505
    page = logged_in.get(f"/fx?view=a{a.id}").text
    assert f'href="/fx?view=a{b.id}"' in page
