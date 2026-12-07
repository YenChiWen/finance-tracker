import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app
from app.models import CategoryKind
from app.services import categories as category_svc
from tests.conftest import PASSWORD


@pytest.fixture
def client():
    auth._failures.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def logged_in(client, user):
    r = client.post("/login", data={"username": "alice", "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303
    return client


def test_requires_login(client):
    r = client.get("/transactions", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_wrong_password_and_lockout(client, user):
    for _ in range(auth.MAX_FAILURES):
        r = client.post("/login", data={"username": "alice", "password": "bad"})
        assert r.status_code == 400 and "帳號或密碼錯誤" in r.text
    r = client.post("/login", data={"username": "alice", "password": PASSWORD})
    assert "失敗次數過多" in r.text


def test_add_and_list_transaction(logged_in, db, user, bank):
    lunch = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "飲食>午餐")
    db.commit()
    r = logged_in.post(
        "/transactions",
        data={"month": "2024-03", "date": "2024-03-10", "type": "expense", "amount": "1,250",
              "account_id": str(bank.id), "category_id": str(lunch.id), "note": "便當"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "已記下" in r.text and "便當" in r.text and "1,250" in r.text
    assert 'id="tx-list" hx-swap-oob="true"' in r.text  # 背後的清單同時更新

    page = logged_in.get("/transactions?month=2024-03")
    assert "便當" in page.text

    report = logged_in.get("/reports/monthly?month=2024-03")
    assert report.status_code == 200 and "1,250" in report.text


def test_add_transaction_error_keeps_input(logged_in, bank):
    r = logged_in.post(
        "/transactions",
        data={"month": "2024-03", "date": "2024-03-10", "type": "expense", "amount": "abc",
              "account_id": str(bank.id), "note": "保留我"},
        headers={"HX-Request": "true"},
    )
    assert "金額必須是整數" in r.text and "保留我" in r.text


@pytest.mark.parametrize(
    "path",
    [
        "/transactions", "/transactions/new", "/accounts", "/accounts/new",
        "/accounts/new?type=cash", "/accounts/new?type=credit_card", "/accounts/new?type=loan",
        "/accounts/new?type=property", "/accounts/new?type=other_asset",
        "/categories", "/categories?kind=income", "/categories/new?kind=expense",
        "/reports/monthly", "/reports/yearly", "/reports/balance", "/reports/balance?year=2099",
        "/transactions?view=calendar", "/transactions?view=calendar&day=2024-03-05",
    ],
)
def test_pages_render(logged_in, bank, card, path):
    r = logged_in.get(path)
    assert r.status_code == 200


def test_create_account_via_form(logged_in):
    r = logged_in.post(
        "/accounts/new",
        data={"name": "富邦數位", "type": "bank", "balance": "5,000"},
        follow_redirects=True,
    )
    assert "富邦數位" in r.text and "5,000" in r.text


def test_account_form_fields_depend_on_type(logged_in):
    cash = logged_in.get("/accounts/new?type=cash").text
    card = logged_in.get("/accounts/new?type=credit_card").text
    assert 'name="institution"' not in cash and 'name="statement_day"' not in cash
    assert 'name="institution"' in card and 'name="statement_day"' in card


def test_credit_card_debt_entered_as_positive(logged_in, db, user):
    from app.services import accounts as account_svc

    logged_in.post("/accounts/new", data={"name": "卡", "type": "credit_card", "balance": "3,000"})
    acc = account_svc.get_by_name(db, user.id, "卡")
    assert acc.opening_balance == -3000
    page = logged_in.get("/accounts").text
    assert "未繳" in page and "3,000" in page


def test_edit_and_delete_transaction_closes_sheet(logged_in, db, user, bank):
    import datetime as dt
    from app.services import transactions as tx_svc

    food = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "飲食")
    tx = tx_svc.create(db, user.id, date=dt.date(2024, 3, 1), type_="expense", amount=5,
                       account_id=bank.id, category_id=food.id)
    hx = {"HX-Request": "true"}
    r = logged_in.post(
        f"/transactions/{tx.id}", headers=hx,
        data={"month": "2024-03", "date": "2024-03-01", "type": "expense", "amount": "9",
              "account_id": str(bank.id), "category_id": str(food.id)},
    )
    assert r.headers.get("HX-Trigger-After-Swap") == "closeSheet"
    r = logged_in.post(f"/transactions/{tx.id}/delete", headers=hx, data={"month": "2024-03"})
    assert r.headers.get("HX-Trigger-After-Swap") == "closeSheet"


def test_category_delete_requires_target_when_used(logged_in, db, user, bank):
    import datetime as dt
    from app.services import transactions as tx_svc

    food = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "飲食")
    other = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "其他")
    tx_svc.create(db, user.id, date=dt.date(2024, 3, 1), type_="expense", amount=5,
                  account_id=bank.id, category_id=food.id)
    hx = {"HX-Request": "true"}
    r = logged_in.post(f"/categories/{food.id}/delete", headers=hx, data={})
    assert "請選擇" in r.text
    r = logged_in.post(f"/categories/{food.id}/delete", headers=hx, data={"move_to": str(other.id)})
    assert r.headers.get("HX-Redirect") == "/categories?kind=expense"


def test_cannot_open_other_users_transaction(client, db, user, other_user, bank):
    from app.services import transactions as tx_svc
    import datetime as dt

    food = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "飲食")
    tx = tx_svc.create(db, user.id, date=dt.date(2024, 3, 1), type_="expense", amount=5,
                       account_id=bank.id, category_id=food.id)
    client.post("/login", data={"username": "bob", "password": PASSWORD})
    r = client.get(f"/transactions/{tx.id}/edit")
    assert r.status_code == 404


def test_property_account_and_revalue_flow(logged_in, db, user):
    from app.services import accounts as account_svc

    page = logged_in.get("/accounts/new?type=property").text
    assert "目前價值" in page and 'name="statement_day"' not in page
    logged_in.post("/accounts/new", data={"name": "房子", "type": "property", "balance": "6,600,000"})
    house = account_svc.get_by_name(db, user.id, "房子")
    edit = logged_in.get(f"/accounts/{house.id}/edit").text
    assert "更新目前價值" in edit and "6,600,000" in edit

    r = logged_in.post(f"/accounts/{house.id}/revalue",
                       data={"value": "7,000,000", "date": "2026-11-19"}, follow_redirects=True)
    assert "7,000,000" in r.text
    listing = logged_in.get("/transactions?month=2026-11&view=list").text
    assert "價值調整" in listing
    sheet = logged_in.get("/transactions?month=2026-11")
    assert sheet.status_code == 200


def test_bank_edit_page_has_no_revalue(logged_in, bank):
    assert "更新目前價值" not in logged_in.get(f"/accounts/{bank.id}/edit").text


def test_add_button_and_rows_work_without_javascript(logged_in, db, user, bank):
    """手機上腳本沒載入時，「記一筆」和每一筆紀錄仍然是可以點的連結（整頁表單）。"""
    import datetime as dt
    from app.services import transactions as tx_svc

    food = category_svc.get_or_create_path(db, user.id, CategoryKind.EXPENSE, "飲食")
    tx = tx_svc.create(db, user.id, date=dt.date(2024, 3, 1), type_="expense", amount=5,
                       account_id=bank.id, category_id=food.id)
    page = logged_in.get("/transactions?month=2024-03&view=list").text
    assert '<a class="fab" href="/transactions/new?' in page
    assert f'href="/transactions/{tx.id}/edit?' in page
    assert "/static/vendor/htmx-1.9.12.min.js" in page  # 不依賴外部 CDN

    full = logged_in.get("/transactions/new?month=2024-03").text  # 一般請求 → 整頁
    assert 'data-page="sheet"' in full and "hx-post" not in full.split("<form", 1)[1].split(">", 1)[0]

    edit_full = logged_in.get(f"/transactions/{tx.id}/edit").text
    assert f'action="/transactions/{tx.id}/delete"' in edit_full  # 刪除是一般表單
    edit_sheet = logged_in.get(f"/transactions/{tx.id}/edit", headers={"HX-Request": "true"}).text
    assert f'hx-post="/transactions/{tx.id}/delete"' in edit_sheet

    r = logged_in.post("/transactions", data={
        "month": "2024-03", "date": "2024-03-02", "type": "expense", "amount": "12",
        "account_id": str(bank.id), "category_id": str(food.id),
    }, follow_redirects=False)
    assert r.status_code == 303


def test_done_refreshes_when_target_is_same_page():
    from starlette.requests import Request as R

    from app.web import done

    def req(current):
        return R({"type": "http", "headers": [(b"hx-request", b"true"), (b"hx-current-url", current.encode())]})

    same = done(req("http://x/stocks"), "/stocks#pledges")
    assert same.headers.get("HX-Refresh") == "true"
    other = done(req("http://x/transactions"), "/stocks#pledges")
    assert other.headers.get("HX-Redirect") == "/stocks#pledges"
