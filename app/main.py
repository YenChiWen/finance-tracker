"""FastAPI 進入點。啟動：uvicorn app.main:app --reload"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.admin import add_transfer_routes, mount_admin, switch_user
from app.auth import AdminOnly, LoginRequired
from app.config import get_settings
from app.routers import ai_copy, accounts, auth_pages, categories, dashboard, fx, loans, market, properties, recurring, reports, shortcuts, stocks, transactions
from app.routers import settings as settings_pages
from app.services.common import ServiceError
from app.web import templates


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Finance Tracker", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        # 示範模式用不同的 cookie，避免示範帳號的登入狀態被拿去登入真正的資料庫
        session_cookie="finance_demo_session" if settings.demo_mode else "finance_session",
        max_age=60 * 60 * 24 * 7,
        same_site="lax",
        https_only=settings.secure_cookies,
    )
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, _exc: LoginRequired):
        if request.headers.get("HX-Request") == "true":
            return RedirectResponse("/login", status_code=200, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(AdminOnly)
    async def _admin_only(request: Request, _exc: AdminOnly):
        if request.headers.get("HX-Request") == "true":
            return RedirectResponse("/admin/", status_code=200, headers={"HX-Redirect": "/admin/"})
        return RedirectResponse("/admin/", status_code=303)

    @app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError):
        return templates.TemplateResponse(
            request, "error.html", {"message": str(exc)}, status_code=404
        )

    if settings.auto_market_update:
        @app.on_event("startup")
        def _market_scheduler():
            from app.db import session_factory
            from app.services import market

            market.start_scheduler(session_factory())

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    for router in (
        auth_pages.router,
        transactions.router,
        dashboard.router,
        accounts.router,
        categories.router,
        reports.router,
        fx.router,
        stocks.router,
        properties.router,
        loans.router,
        recurring.router,
        shortcuts.router,
        market.router,
        settings_pages.router,
        ai_copy.router,
    ):
        app.include_router(router)
    mount_admin(app)  # /admin：直接瀏覽、修改資料表
    app.add_api_route("/admin-switch/{uid}", switch_user, methods=["GET"], include_in_schema=False)
    add_transfer_routes(app)
    return app


app = create_app()
