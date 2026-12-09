import datetime as dt
import json

import pytest

from app.models import AccountType, Shortcut
from app.services import accounts as account_svc
from app.services import loans, stocks
from app.services import shortcuts as svc
from app.services import transactions as tx_svc
from app.services.common import ServiceError
from tests.test_web import client, logged_in  # noqa: F401

TODAY = dt.date(2026, 12, 7)


@pytest.fixture
def bank(db, user):
    return account_svc.create(db, user.id, "交割戶", AccountType.BANK, opening_balance=500_000, use_stock=True)


@pytest.fixture
def home(db, user):
    return account_svc.create(db, user.id, "家用", AccountType.BANK)


@pytest.fixture
def loan(db, user, bank):
    return loans.create(db, user.id, kind="credit", direction="borrow", name="信貸", counterparty="",
                        date=dt.date(2026, 11, 2), principal="100000", paid_before="", rate="3",
                        term_months="12", grace_months="", method="annuity", pay_day="", account_id=bank.id,
                        pay_account_id=bank.id, property_id="", note="")


def step(action, ask=(), **values):
    return {"action": action, "values": {k: str(v) for k, v in values.items()}, "ask": list(ask)}


def income_cat(db, user):
    from app.models import CategoryKind
    from app.services import categories as category_svc

    return category_svc.list_categories(db, user.id, CategoryKind.INCOME)[0].id


def bal(db, user, acc):
    return account_svc.balances(db, user.id).get(acc.id, 0)


def test_every_action_has_runner():
    assert len(svc.ACTIONS) >= 15
    for a in svc.ACTIONS.values():
        assert a.fields and callable(a.run)


def test_transfer_runs_and_undoes(db, user, bank, home):
    sc = svc.save(db, user.id, None, name="家用", icon="👪", confirm=False,
                  steps=[step("transfer", amount=8000, account_id=bank.id, to_account_id=home.id)])
    assert not svc.needs_input(sc)
    r = svc.run(db, user.id, sc, TODAY)
    assert bal(db, user, home) == 8_000
    svc.undo(db, user.id, r["records"])
    assert bal(db, user, home) == 0


def test_required_fields_or_ask(db, user, bank):
    with pytest.raises(ServiceError):
        svc.save(db, user.id, None, name="空", icon="", confirm=False, steps=[step("expense", account_id=bank.id)])
    sc = svc.save(db, user.id, None, name="午餐", icon="", confirm=False,
                  steps=[step("expense", ask=["amount", "category_id"], account_id=bank.id)])
    assert svc.needs_input(sc)
    from app.services import categories as category_svc
    from app.models import CategoryKind

    food = category_svc.list_categories(db, user.id, CategoryKind.EXPENSE)[0]
    svc.run(db, user.id, sc, TODAY, [{"amount": "120", "category_id": str(food.id)}])
    assert bal(db, user, bank) == 500_000 - 120


def test_multi_step_rolls_back_on_failure(db, user, bank, home, loan):
    start = bal(db, user, bank)
    sc = svc.save(db, user.id, None, name="發薪日", icon="💰", confirm=False, steps=[
        step("income", amount=50000, account_id=bank.id, category_id=income_cat(db, user)),
        step("loan_payment", loan_id=loan.id, amount=10000),
        step("transfer", amount=8000, account_id=bank.id, to_account_id=home.id),
    ])
    r = svc.run(db, user.id, sc, TODAY)
    assert len(r["records"]) == 3 and bal(db, user, home) == 8_000
    db.expire_all()
    assert loans.get(db, user.id, loan.id).payments[0].total == 10_000
    svc.undo(db, user.id, r["records"])
    db.expire_all()
    assert bal(db, user, bank) == start and loans.get(db, user.id, loan.id).payments == []
    # 第二步失敗（股票代號不存在的質押）→ 第一步也撤銷
    bad = svc.save(db, user.id, None, name="壞", icon="", confirm=False, steps=[
        step("income", amount=100, account_id=bank.id, category_id=income_cat(db, user)),
        step("stock_trade", kind="sell", account_id=bank.id, symbol="9999", shares=1000, price=10),
    ])
    with pytest.raises(ServiceError):
        svc.run(db, user.id, bad, TODAY)
    assert bal(db, user, bank) == start


def test_stock_and_deposit_actions(db, user, bank):
    sc = svc.save(db, user.id, None, name="0050", icon="📈", confirm=False, steps=[
        step("deposit", direction="in", amount=20000, account_id=bank.id),
        step("stock_trade", kind="buy", account_id=bank.id, symbol="0050", shares=100, price=200),
    ])
    r = svc.run(db, user.id, sc, TODAY)
    [t] = stocks.list_trades(db, user.id)
    assert t.shares == 100 and [k for k, _ in r["records"]] == ["deposit", "stock"]


def test_legacy_format_still_runs(db, user, bank, home):
    sc = Shortcut(user_id=user.id, name="舊", icon="⚡", action="tx", auto=True,
                  data=json.dumps({"type": "transfer", "amount": "500", "account_id": bank.id, "to_account_id": home.id}))
    db.add(sc)
    db.commit()
    svc.run(db, user.id, sc, TODAY)
    assert bal(db, user, home) == 500


def test_shortcut_pages(logged_in, db, user, bank, home):  # noqa: F811
    h = {"HX-Request": "true"}
    assert logged_in.get("/shortcuts").status_code == 200
    assert "加入動作" in logged_in.get("/shortcuts/new", headers=h).text
    r = logged_in.post("/shortcuts/form", headers=h, data={"name": "家用", "icon": "👪", "op": "add:transfer"})
    assert "s0_action" in r.text and "轉入帳戶" in r.text
    r = logged_in.post("/shortcuts", headers=h, data={
        "name": "家用", "icon": "👪", "s0_action": "transfer", "s0_v_amount": "8000",
        "s0_v_account_id": str(bank.id), "s0_v_to_account_id": str(home.id)})
    assert r.status_code == 204
    [sc] = svc.list_all(db, user.id)
    assert "家用" in logged_in.get("/shortcuts").text
    assert logged_in.get(f"/shortcuts/{sc.id}/edit", headers=h).status_code == 200
    r = logged_in.post(f"/shortcuts/{sc.id}/run", headers=h)
    assert "已記下" in r.text and "復原" in r.text
    assert len(tx_svc.list_between(db, user.id, dt.date(2000, 1, 1), dt.date(2100, 1, 1))) == 1
    # 每次詢問金額 → 按下去先跳出只問金額的表單
    logged_in.post(f"/shortcuts/{sc.id}", headers=h, data={
        "name": "家用", "icon": "👪", "s0_action": "transfer", "s0_ask_amount": "1",
        "s0_v_account_id": str(bank.id), "s0_v_to_account_id": str(home.id)})
    r = logged_in.get(f"/shortcuts/{sc.id}/run", headers=h)
    assert 'name="a0_amount"' in r.text and "a0_account_id" not in r.text
    r = logged_in.post(f"/shortcuts/{sc.id}/run", headers=h, data={"from_sheet": "1", "date": "2026-12-01", "a0_amount": "3000"})
    assert "hx-swap-oob" in r.text and bal(db, user, home) == 11_000
    logged_in.post(f"/shortcuts/{sc.id}/delete", headers=h)
    assert svc.list_all(db, user.id) == []


def test_loan_choices_grouped_by_direction(db, user, bank, loan):
    """快捷鍵的貸款下拉選單：繳款（借入）和收款（借出）分成兩區。"""
    from app.routers.shortcuts import _choices

    lend = loans.create(db, user.id, kind="credit", direction="lend", name="借給朋友", counterparty="",
                        date=dt.date(2026, 11, 2), principal="50000", paid_before="", rate="0",
                        term_months="10", grace_months="", method="annuity", pay_day="", account_id=bank.id,
                        pay_account_id=bank.id, property_id="", note="")
    groups = dict(_choices(db, user)["loan_groups"])
    assert groups == {"繳款（借入）": [(str(loan.id), "信貸")], "收款（借出）": [(str(lend.id), "借給朋友")]}
