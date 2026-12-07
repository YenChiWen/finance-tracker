import datetime as dt

from app.models import AccountType
from app.services import accounts as account_svc
from app.services import overview
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture

TODAY = dt.date(2026, 11, 20)


def test_structure_and_trend(db, user):
    account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=80_000, opening_date=dt.date(2026, 1, 1))
    account_svc.create(db, user.id, "街口", AccountType.STORED_VALUE, opening_balance=20_000, opening_date=dt.date(2026, 1, 1))
    account_svc.create(db, user.id, "錢包", AccountType.CASH, opening_balance=7_000, opening_date=dt.date(2026, 1, 1))  # 現金不列入
    account_svc.create(db, user.id, "玉山卡", AccountType.CREDIT_CARD, opening_balance=-5_000,
                       opening_date=dt.date(2026, 1, 1))
    ov = overview.build(db, user.id, 12, TODAY)
    assert ov.total_assets == 100_000 and ov.total_liabilities == 5_000 and ov.net_worth == 95_000
    shares = {s.label: round(s.share, 2) for s in ov.assets.slices}
    assert shares == {"銀行存款": 0.8, "電子支付／儲值": 0.2}
    assert ov.liabilities.total == 5_000
    # 1 月才開始記帳：2025/12 沒有資料，所以只有 11 個月
    assert len(ov.trend.months) == 11 and ov.trend.months[-1].net == 95_000
    # 同一個群組在圓餅圖和長條圖是同一個顏色
    colors = dict(ov.trend.legend)
    assert all(s.color == colors[s.label] for s in ov.assets.slices)


def test_negative_group_listed_separately(db, user):
    account_svc.create(db, user.id, "台新", AccountType.BANK, opening_balance=-3_000)
    account_svc.create(db, user.id, "街口", AccountType.STORED_VALUE, opening_balance=10_000)
    ov = overview.build(db, user.id, 12, TODAY)
    assert ov.assets.total == 7_000
    assert [s.label for s in ov.assets.slices] == ["電子支付／儲值"]
    assert ov.assets.negatives == [("銀行存款", -3_000)]


def test_more_than_eight_slices_fold_into_other():
    items = [(f"x{i}", 100 - i, []) for i in range(10)]
    d = overview._donut(items)
    assert len(d.slices) == 8 and d.slices[-1].label == "其他" and d.total == sum(i[1] for i in items)


def test_overview_page(logged_in, db, user):  # noqa: F811
    account_svc.create(db, user.id, "錢包", AccountType.CASH, opening_balance=1_000)
    for months in (12, 36, 60, 7):
        r = logged_in.get(f"/reports/overview?months={months}")
        assert r.status_code == 200 and "資產結構" in r.text


def test_overview_page_empty(logged_in):  # noqa: F811
    r = logged_in.get("/reports/overview")
    assert r.status_code == 200 and "還沒有資料" in r.text
