import re

import pytest

from app import nav
from app.services import users as user_svc
from app.services.common import ServiceError
from tests.conftest import PASSWORD
from tests.test_web import client, logged_in  # noqa: F401  共用 fixture


def nav_labels(html: str) -> list[str]:
    bottom = html.split('<nav class="bottomnav">', 1)[1].split("</nav>", 1)[0]
    return re.findall(r'</span>([^<]+)\s*</a>', bottom)


def active_label(html: str) -> str | None:
    bottom = html.split('<nav class="bottomnav">', 1)[1].split("</nav>", 1)[0]
    m = re.search(r'class="active">\s*<span class="ico">[^<]*</span>([^<]+)', bottom)
    return m.group(1).strip() if m else None


def gear_active(html: str) -> bool:
    return 'class="gear active"' in html


def test_default_nav_is_transactions_and_reports(logged_in):
    html = logged_in.get("/transactions").text
    assert [l.strip() for l in nav_labels(html)] == ["明細", "報表"]
    assert 'class="gear' in html and "設定" not in [l.strip() for l in nav_labels(html)]


def test_accounts_live_under_settings(logged_in):
    for path in ("/settings", "/accounts"):
        html = logged_in.get(path).text
        assert active_label(html) is None and gear_active(html), path
    assert 'href="/accounts"' in logged_in.get("/settings").text


def test_categories_live_under_transactions(logged_in):
    assert 'href="/categories"' in logged_in.get("/transactions").text
    html = logged_in.get("/categories").text
    assert (active_label(html) or "").strip() == "明細" and not gear_active(html)


def test_settings_nav_options_are_nested(logged_in):
    page = logged_in.get("/settings").text

    def is_child_of(child: str, parent: str, next_top: str) -> bool:
        pos = page.index(f'id="nav-{child}"')
        li = page.rfind("<li", 0, pos)
        return (page.index(f'id="nav-{parent}"') < pos < page.index(f'id="nav-{next_top}"')
                and 'class="nav-child"' in page[li:pos])

    assert is_child_of("calendar", "transactions", "reports")
    assert is_child_of("cashflow", "reports", "accounts")
    assert is_child_of("balance", "reports", "accounts")


def test_choose_nav_items(logged_in, db, user):
    r = logged_in.post("/settings/nav", data={"items": ["transactions", "balance", "accounts"]},
                       follow_redirects=True)
    assert "導覽列已更新" in r.text
    html = logged_in.get("/accounts").text
    assert [l.strip() for l in nav_labels(html)] == ["明細", "資產負債表", "帳戶"]
    assert active_label(html) == "帳戶" and not gear_active(html)  # 放到導覽列後，亮的是「帳戶」
    assert active_label(logged_in.get("/reports/balance").text) == "資產負債表"


def test_nav_limits(logged_in, db, user):
    # 可以選超過 5 個：上方全部列出，手機底部前 4 個＋「更多」
    user_svc.set_nav(db, user, [i.key for i in nav.NAV_ITEMS][:7])
    html = logged_in.get("/accounts").text
    assert len(nav_labels(html)) == 7 and "nav-more" in html
    with pytest.raises(ServiceError):
        user_svc.set_nav(db, user, ["hack"])


def test_active_key_prefers_longest_match():
    items = nav.items_for(["transactions", "calendar", "reports", "cashflow", "balance"])
    assert nav.active_key("/transactions?view=calendar", items) == "calendar"
    assert nav.active_key("/transactions?month=2026-11", items) == "transactions"
    assert nav.active_key("/reports/balance?year=2026", items) == "balance"
    assert nav.active_key("/reports/yearly?year=2026", items) == "cashflow"
    assert nav.active_key("/reports/monthly", items) == "reports"
    assert nav.active_key("/settings", items) == "settings"
    assert nav.active_key("/accounts", items) == "settings"  # 帳戶不在導覽列 → 齒輪亮


def test_change_password(logged_in, db, user):
    r = logged_in.post("/settings/password", data={"current": "wrong", "new": "new-pass-123", "confirm": "new-pass-123"})
    assert "目前的密碼不正確" in r.text
    r = logged_in.post("/settings/password",
                       data={"current": PASSWORD, "new": "new-pass-123", "confirm": "new-pass-123"},
                       follow_redirects=True)
    assert "密碼已更新" in r.text
    db.refresh(user)
    assert user_svc.authenticate(db, "alice", "new-pass-123") is not None


def test_logout_from_settings(logged_in):
    assert "登出" in logged_in.get("/settings").text
    logged_in.post("/logout")
    r = logged_in.get("/transactions", follow_redirects=False)
    assert r.status_code == 303


def test_settings_links_to_every_feature(logged_in):
    page = logged_in.get("/settings").text
    manage = page.split("<h3>管理</h3>", 1)[1].split("<h3>導覽列</h3>", 1)[0]
    for item in nav.NAV_ITEMS:
        if item.parent is None:
            assert f'href="{item.href}"' in manage, item.key
        else:  # 子頁面不列在管理裡，從各自的主頁切換
            assert f'href="{item.href}"' not in manage, item.key
    assert "nav-child" not in manage


def test_all_nav_items_off(logged_in, db, user):
    """導覽列可以全部關掉；底部導覽列就不顯示，功能都還能從設定進去。"""
    r = logged_in.post("/settings/nav", data={}, follow_redirects=True)
    assert "導覽列已更新" in r.text
    db.refresh(user)
    assert user.nav_keys == []
    html = logged_in.get("/transactions").text
    assert '<nav class="bottomnav">' not in html
    assert 'class="gear' in html and 'id="sheet"' in html  # 齒輪和記帳視窗都還在
    assert logged_in.get("/reports/balance").status_code == 200


def test_settings_shows_version(logged_in):  # noqa: F811
    from app import __version__

    assert f"v{__version__}" in logged_in.get("/settings").text
