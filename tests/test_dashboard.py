from tests.test_web import client, logged_in  # noqa: F401


def test_dashboard_page(logged_in):  # noqa: F811
    r = logged_in.get("/dashboard")
    assert r.status_code == 200
    assert "淨值" in r.text and "本月還要付" in r.text


def test_dashboard_cash_skips_untracked_accounts(db, user):
    from app.models import AccountType
    from app.services import accounts as account_svc
    from app.services import dashboard

    account_svc.create(db, user.id, "銀行", AccountType.BANK, opening_balance=1000)
    account_svc.create(db, user.id, "零用金", AccountType.CASH, opening_balance=500, track_balance=False)
    assert dashboard.build(db, user.id).cash == 1000
