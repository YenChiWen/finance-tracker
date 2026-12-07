from tests.test_web import client, logged_in  # noqa: F401


def test_dashboard_page(logged_in):  # noqa: F811
    r = logged_in.get("/dashboard")
    assert r.status_code == 200
    assert "淨值" in r.text and "本月還要付" in r.text
