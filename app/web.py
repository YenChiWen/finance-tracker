"""Jinja2 樣板設定與表單解析小工具。"""

import datetime as dt
from pathlib import Path

from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app import __version__, nav
from app.config import get_settings
from app.services import demo
from app.services.common import ServiceError

TEMPLATE_DIR = Path(__file__).parent / "templates"

templates = Jinja2Templates(directory=TEMPLATE_DIR)


def money(value: int | None) -> str:
    if value is None:
        return ""
    return f"{value:,}"


def compact(value: int) -> str:
    """月曆格子空間小：1,234 → 1.2k、52,000 → 52k。"""
    n = abs(value)
    if n < 1000:
        text = str(n)
    elif n < 10_000:
        text = f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    else:
        text = f"{round(n / 1000)}k"
    return ("-" if value < 0 else "") + text


WEEKDAYS = "一二三四五六日"


def weekday(value: dt.date) -> str:
    return WEEKDAYS[value.weekday()]


templates.env.filters["money"] = money
templates.env.filters["weekday"] = weekday
templates.env.filters["compact"] = compact


def wan(value: int) -> str:
    """大金額用「萬／億」：9,560,000 → 956 萬。"""
    from app.services.overview import _money_short

    return _money_short(value)


templates.env.filters["wan"] = wan
templates.env.globals["demo_mode"] = get_settings().demo_mode
templates.env.globals["app_version"] = __version__
templates.env.globals["demo_login"] = (demo.DEMO_USERNAME, demo.DEMO_PASSWORD)


def nav_for(user, request: Request):
    """導覽列項目與目前亮起的那一項。"""
    items = nav.items_for(user.nav_keys if user else None)
    url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return items, nav.active_key(url, items)


templates.env.globals["nav_for"] = nav_for


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def done(request: Request, url: str) -> Response:
    """操作完成後導向某頁：htmx 請求用 HX-Redirect，一般表單用 303。"""
    if is_htmx(request):
        # 目標和目前頁面是同一頁（只差 #錨點）時，瀏覽器只會捲動、不會重新載入，所以改成整頁刷新
        from urllib.parse import urlsplit

        target = urlsplit(url)
        current = urlsplit(request.headers.get("HX-Current-URL", ""))
        if (target.path, target.query) == (current.path, current.query):
            return Response(status_code=204, headers={"HX-Refresh": "true"})
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def opt_int(value: str | None) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ServiceError("數值格式不正確") from exc


def opt_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ServiceError("日期格式不正確") from exc


def parse_month(value: str | None) -> tuple[int, int]:
    """'2024-03' -> (2024, 3)；空值或格式錯誤時回傳本月。"""
    if value:
        try:
            year, month = (int(p) for p in value.split("-"))
            if 1 <= month <= 12:
                return year, month
        except ValueError:
            pass
    today = dt.date.today()
    return today.year, today.month


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def static_url(path: str) -> str:
    """靜態檔加上修改時間當版本號，更新程式後瀏覽器才不會繼續用舊的快取。"""
    from pathlib import Path

    f = Path(__file__).parent / "static" / path
    try:
        return f"/static/{path}?v={int(f.stat().st_mtime)}"
    except OSError:
        return f"/static/{path}"


templates.env.globals["static_url"] = static_url
