import datetime as dt

import pytest

from app import cli
from app.config import get_settings
from app.models import AccountType
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import demo
from app.services import reports as report_svc
from app.services import users as user_svc
from app.services.common import ServiceError

TODAY = dt.date(2026, 11, 19)


def test_generate_demo(db, user):
    stats = demo.generate(db, user.id, today=TODAY)
    assert stats.accounts == 5 and stats.transactions > 600

    balances = account_svc.balances(db, user.id)
    by_name = {a.name: balances[a.id] for a in account_svc.list_accounts(db, user.id)}
    assert by_name["現金"] >= 0 and by_name["LINE Pay"] >= 0  # 不夠時會自動補錢
    assert by_name["玉山 Pi 卡"] <= 0 and by_name["台新 Richart"] > 0

    report = report_svc.monthly(db, user.id, 2026, 10)
    assert report.income_total > 0 and report.expense_total > 0
    assert len(category_svc.list_categories(db, user.id)) == 14  # 只用現有分類


def test_generate_refuses_user_with_accounts(db, user):
    account_svc.create(db, user.id, "我的現金", AccountType.CASH)
    with pytest.raises(ServiceError):
        demo.generate(db, user.id, today=TODAY)


def test_init_demo_requires_demo_mode(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_mode", False)
    assert cli.main(["init-demo"]) == 1
    assert user_svc.get_by_username(db, demo.DEMO_USERNAME) is None


def test_init_demo_creates_demo_user_once(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_mode", True)
    assert cli.main(["init-demo"]) == 0
    user = user_svc.get_by_username(db, demo.DEMO_USERNAME)
    assert user_svc.authenticate(db, demo.DEMO_USERNAME, demo.DEMO_PASSWORD).id == user.id
    count = len(account_svc.list_accounts(db, user.id))
    assert count == 5

    assert cli.main(["init-demo"]) == 0  # 再執行一次不會重複產生
    assert len(account_svc.list_accounts(db, user.id)) == count


def test_demo_net_worth_includes_house_and_stocks(db, user):
    demo.generate(db, user.id, today=TODAY)
    bs = report_svc.balance_sheet(db, user.id, 2026, today=TODAY)
    labels = {g.label for g in bs.assets}
    assert {"股票", "外幣", "不動產", "借出款項"} <= labels
    assert {g.label for g in bs.liabilities} >= {"貸款", "股票質押"}
    assert bs.net_worth[-1] > 0  # 有房子也有房貸，淨值應該是正的
