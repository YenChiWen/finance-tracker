import datetime as dt

import pytest

from app.models import CategoryKind, TxType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import reports as report_svc
from app.services import transactions as tx_svc
from app.services import users as user_svc
from app.services.common import ServiceError, parse_amount

D = dt.date(2024, 3, 10)


def cat(db, user, path, kind=CategoryKind.EXPENSE):
    return category_svc.get_or_create_path(db, user.id, kind, path)


def test_password_hash_roundtrip():
    stored = user_svc.hash_password("secret-123")
    assert user_svc.verify_password("secret-123", stored)
    assert not user_svc.verify_password("wrong", stored)


def test_authenticate(db, user):
    assert user_svc.authenticate(db, "alice", "correct-horse-1").id == user.id
    assert user_svc.authenticate(db, "alice", "nope") is None
    assert user_svc.authenticate(db, "nobody", "x") is None


def test_new_user_gets_small_default_categories(db, user):
    cats = category_svc.list_categories(db, user.id)
    names = {c.full_name for c in cats}
    assert {"飲食", "交通", "薪資"} <= names
    assert all(c.parent_id is None for c in cats)  # 預設沒有子分類
    assert len(cats) <= 15
    assert all(c.icon for c in cats)


@pytest.mark.parametrize("raw,expected", [("1,200", 1200), (" 35 ", 35), (7, 7)])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "-5", "abc", "100-200", "1/0", "__import__('os')", "2**10", "a+1"])
def test_parse_amount_rejects(raw):
    with pytest.raises(ServiceError):
        parse_amount(raw)


def test_balances_expense_income_transfer(db, user, bank, card):
    food = cat(db, user, "飲食>午餐")
    salary = cat(db, user, "工作>薪資", CategoryKind.INCOME)
    tx_svc.create(db, user.id, date=D, type_="expense", amount=120, account_id=bank.id, category_id=food.id)
    tx_svc.create(db, user.id, date=D, type_="income", amount=50_000, account_id=bank.id, category_id=salary.id)
    # 刷卡 300，再從銀行繳卡費 300
    tx_svc.create(db, user.id, date=D, type_="expense", amount=300, account_id=card.id, category_id=food.id)
    assert account_svc.balances(db, user.id)[card.id] == -300
    tx_svc.create(db, user.id, date=D, type_="transfer", amount=300, account_id=bank.id, to_account_id=card.id)

    bal = account_svc.balances(db, user.id)
    assert bal[bank.id] == 10_000 - 120 + 50_000 - 300
    assert bal[card.id] == 0

    # 繳卡費不會讓支出重複計算
    report = report_svc.monthly(db, user.id, 2024, 3)
    assert report.expense_total == 420
    assert report.income_total == 50_000


def test_balances_as_of_date(db, user, bank):
    food = cat(db, user, "飲食")
    tx_svc.create(db, user.id, date=D, type_="expense", amount=100, account_id=bank.id, category_id=food.id)
    assert account_svc.balances(db, user.id, D - dt.timedelta(days=1))[bank.id] == 10_000
    assert account_svc.balances(db, user.id, D)[bank.id] == 9_900


def test_opening_balance_starts_on_opening_date(db, user):
    acc = account_svc.create(db, user.id, "新帳戶", opening_balance=500, opening_date=D)
    assert account_svc.balances(db, user.id, D - dt.timedelta(days=1))[acc.id] == 0
    assert account_svc.balances(db, user.id, D)[acc.id] == 500


def test_soft_delete_excluded_from_balance(db, user, bank):
    food = cat(db, user, "飲食")
    tx = tx_svc.create(db, user.id, date=D, type_="expense", amount=100, account_id=bank.id, category_id=food.id)
    tx_svc.delete(db, user.id, tx.id)
    assert account_svc.balances(db, user.id)[bank.id] == 10_000
    with pytest.raises(ServiceError):
        tx_svc.get(db, user.id, tx.id)


def test_update_transaction_changes_type(db, user, bank, card):
    food = cat(db, user, "飲食")
    tx = tx_svc.create(db, user.id, date=D, type_="expense", amount=100, account_id=bank.id, category_id=food.id)
    tx_svc.update(
        db, user.id, tx.id, date=D, type_="transfer", amount=100,
        account_id=bank.id, to_account_id=card.id, category_id=food.id, note="",
    )
    tx = tx_svc.get(db, user.id, tx.id)
    assert tx.type == TxType.TRANSFER and tx.category_id is None


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"type_": "transfer", "to_account_id": "same"}, "同一個帳戶"),
        ({"type_": "transfer", "to_account_id": None}, "轉入帳戶"),
        ({"type_": "expense", "category_id": None}, "分類"),
        ({"type_": "expense", "category_id": "income"}, "不符"),
        ({"type_": "expense", "date": None}, "日期"),
        ({"type_": "bogus"}, "種類"),
    ],
)
def test_validation(db, user, bank, kwargs, message):
    food = cat(db, user, "飲食")
    salary = cat(db, user, "工作>薪資", CategoryKind.INCOME)
    args = {"date": D, "type_": "expense", "amount": 10, "account_id": bank.id, "category_id": food.id}
    args.update(kwargs)
    if args.get("to_account_id") == "same":
        args["to_account_id"] = bank.id
    if args.get("category_id") == "income":
        args["category_id"] = salary.id
    with pytest.raises(ServiceError, match=message):
        tx_svc.create(db, user.id, **args)


def test_users_cannot_touch_each_others_data(db, user, other_user, bank):
    other_food = cat(db, other_user, "飲食")
    with pytest.raises(ServiceError):
        tx_svc.create(
            db, other_user.id, date=D, type_="expense", amount=10,
            account_id=bank.id, category_id=other_food.id,
        )
    assert account_svc.list_accounts(db, other_user.id) == []


def test_account_name_unique_per_user(db, user, other_user, bank):
    with pytest.raises(ServiceError):
        account_svc.create(db, user.id, "台新")
    account_svc.create(db, other_user.id, "台新")  # 別人可以用同名


def test_category_rules(db, user):
    food = category_svc.list_categories(db, user.id, CategoryKind.EXPENSE)[0]
    child = category_svc.create(db, user.id, CategoryKind.EXPENSE, "宵夜", food.id)
    with pytest.raises(ServiceError, match="兩層"):
        category_svc.create(db, user.id, CategoryKind.EXPENSE, "太深", child.id)
    with pytest.raises(ServiceError, match="已存在"):
        category_svc.create(db, user.id, CategoryKind.EXPENSE, "宵夜", food.id)


def test_yearly_report(db, user, bank):
    food = cat(db, user, "飲食>午餐")
    salary = cat(db, user, "工作>薪資", CategoryKind.INCOME)
    tx_svc.create(db, user.id, date=dt.date(2024, 1, 5), type_="expense", amount=100, account_id=bank.id, category_id=food.id)
    tx_svc.create(db, user.id, date=dt.date(2024, 2, 5), type_="expense", amount=200, account_id=bank.id, category_id=food.id)
    tx_svc.create(db, user.id, date=dt.date(2024, 2, 5), type_="income", amount=1000, account_id=bank.id, category_id=salary.id)
    report = report_svc.yearly(db, user.id, 2024)
    assert report.expense_rows[0].label == "飲食"
    assert report.expense_rows[0].months[:2] == [100, 200]
    assert report.income_total.total == 1000
    assert report.net.months[1] == 800


def test_delete_category_moves_transactions(db, user, bank):
    food = cat(db, user, "飲食>早餐")
    other = cat(db, user, "其他")
    tx = tx_svc.create(db, user.id, date=D, type_="expense", amount=80, account_id=bank.id, category_id=food.id)
    top = food.parent
    with pytest.raises(ServiceError, match="請選擇"):
        category_svc.delete(db, user.id, top.id)
    db.rollback()
    with pytest.raises(ServiceError, match="要刪除"):
        category_svc.delete(db, user.id, top.id, food.id)  # 不能移到即將刪除的子分類
    db.rollback()
    moved = category_svc.delete(db, user.id, top.id, other.id)
    assert moved == 1
    assert tx_svc.get(db, user.id, tx.id).category_id == other.id
    assert "飲食" not in {c.name for c in category_svc.list_categories(db, user.id)}


def test_delete_unused_category(db, user):
    pet = category_svc.create(db, user.id, CategoryKind.EXPENSE, "寵物", icon="🐶")
    assert category_svc.delete(db, user.id, pet.id) == 0


def test_inactive_top_hides_children_from_picker(db, user):
    sub = cat(db, user, "飲食>早餐")
    category_svc.set_active(db, user.id, sub.parent_id, False)
    active = category_svc.list_categories(db, user.id, CategoryKind.EXPENSE, active_only=True)
    assert sub.id not in {c.id for c in active}


def test_reset_categories_only_without_transactions(db, user, bank):
    category_svc.create(db, user.id, CategoryKind.EXPENSE, "自訂")
    category_svc.reset_to_defaults(db, user.id)
    assert "自訂" not in {c.name for c in category_svc.list_categories(db, user.id)}
    food = cat(db, user, "飲食")
    tx_svc.create(db, user.id, date=D, type_="expense", amount=1, account_id=bank.id, category_id=food.id)
    with pytest.raises(ServiceError):
        category_svc.reset_to_defaults(db, user.id)


def test_move_order(db, user):
    tops = [c for c in category_svc.list_categories(db, user.id, CategoryKind.EXPENSE)]
    category_svc.move_order(db, user.id, tops[1].id, -1)
    after = category_svc.list_categories(db, user.id, CategoryKind.EXPENSE)
    assert [after[0].id, after[1].id] == [tops[1].id, tops[0].id]


def test_delete_account_only_when_unused(db, user, bank, card):
    food = cat(db, user, "飲食")
    tx_svc.create(db, user.id, date=D, type_="expense", amount=1, account_id=bank.id, category_id=food.id)
    with pytest.raises(ServiceError, match="停用"):
        account_svc.delete(db, user.id, bank.id)
    account_svc.delete(db, user.id, card.id)
    assert account_svc.get_by_name(db, user.id, "玉山卡") is None


def test_balance_sheet(db, user, bank, card):
    loan = account_svc.create(db, user.id, "房貸", "loan", opening_balance=-500_000,
                              opening_date=dt.date(2024, 2, 1))
    food = cat(db, user, "飲食")
    tx_svc.create(db, user.id, date=dt.date(2024, 1, 10), type_="expense", amount=300,
                  account_id=card.id, category_id=food.id)
    tx_svc.create(db, user.id, date=dt.date(2024, 2, 1), type_="transfer", amount=10_000,
                  account_id=bank.id, to_account_id=loan.id)

    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 3, 15))
    assert bs.months == [1, 2, 3] and bs.as_of == dt.date(2024, 3, 15)
    assert bs.total_assets == [10_000, 0, 0]
    # 負債以正數表示；房貸 2 月才開始記帳，1 月顯示為 None
    loan_line = next(l for g in bs.liabilities for l in g.accounts if l.label == "房貸")
    assert loan_line.values == [None, 490_000, 490_000]
    assert bs.total_liabilities == [300, 490_300, 490_300]
    assert bs.net_worth == [9_700, -490_300, -490_300]
    assert bs.growth[0] is None
    assert bs.debt_ratio[0] == pytest.approx(0.03)


def test_balance_sheet_future_year_is_empty(db, user, bank):
    bs = report_svc.balance_sheet(db, user.id, 2099, today=dt.date(2026, 1, 1))
    assert bs.months == [] and bs.assets == []


def test_revalue_asset_is_not_cash_flow(db, user, bank):
    stocks = account_svc.create(db, user.id, "證券", "other_asset", opening_balance=100_000,
                                opening_date=dt.date(2024, 1, 1))
    tx_svc.create(db, user.id, date=dt.date(2024, 1, 5), type_="transfer", amount=10_000,
                  account_id=bank.id, to_account_id=stocks.id)
    up = tx_svc.revalue(db, user.id, stocks.id, dt.date(2024, 1, 31), "125,000", "月底")
    assert up.amount == 15_000 and up.type == "adjustment"
    down = tx_svc.revalue(db, user.id, stocks.id, dt.date(2024, 2, 29), 120_000)
    assert down.amount == -5_000
    assert tx_svc.revalue(db, user.id, stocks.id, dt.date(2024, 2, 29), 120_000) is None  # 沒變動

    assert account_svc.balances(db, user.id)[stocks.id] == 120_000
    # 價值調整不算收入或支出
    assert report_svc.monthly(db, user.id, 2024, 1).income_total == 0
    year = report_svc.yearly(db, user.id, 2024)
    assert year.income_total.total == 0 and year.expense_total.total == 0
    # 但會反映在資產負債表
    bs = report_svc.balance_sheet(db, user.id, 2024, today=dt.date(2024, 2, 29))
    invest = next(g for g in bs.assets if g.label == "其他資產")
    assert invest.subtotal == [125_000, 120_000]


def test_revalue_rules(db, user, bank):
    with pytest.raises(ServiceError, match="只有"):
        tx_svc.revalue(db, user.id, bank.id, D, 1)
    house = account_svc.create(db, user.id, "房子", "property", opening_balance=5_000_000)
    with pytest.raises(ServiceError, match="負數"):
        tx_svc.revalue(db, user.id, house.id, D, -1)
    with pytest.raises(ServiceError, match="更新價值"):
        tx_svc.create(db, user.id, date=D, type_="adjustment", amount=5, account_id=house.id)


@pytest.mark.parametrize("raw, expected", [
    ("200+121", 321), ("１２０＋８０", 200), ("3*45", 135), ("3x45", 135), ("(120+80)/2", 100),
    ("100/3", 33), ("12.5", 13), ("1,200+300", 1500), ("500−120", 380), (" 75 ", 75),
])
def test_parse_amount_formula(raw, expected):
    assert parse_amount(raw) == expected
