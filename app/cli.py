"""管理指令。

    python -m app.cli migrate                 # 建立或升級資料庫結構
    python -m app.cli create-user <帳號>      # 建立使用者（會詢問密碼）
    python -m app.cli create-user <帳號> --admin  # 建立管理員（只能進 /admin）
    python -m app.cli set-password <帳號>     # 重設密碼
    python -m app.cli backup                  # 備份資料庫
    python -m app.cli init-demo               # 建立示範帳號與示範資料（./start.sh --demo 會自動執行）
"""

import argparse
import getpass
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config import get_settings
from app.db import session_factory
from app.services import users as user_svc
from app.services.backup import backup_database
from app.services.common import ServiceError

ROOT = Path(__file__).resolve().parent.parent


def migrate() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    with session_factory()() as db:
        if user_svc.ensure_default_admin(db):
            print("已建立預設管理員 admin（密碼 admin），請盡快用 set-password admin 改密碼")


def _ask_password() -> str:
    pw = getpass.getpass("密碼（至少 8 個字元）：")
    if pw != getpass.getpass("再輸入一次："):
        raise ServiceError("兩次輸入的密碼不同")
    return pw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="建立或升級資料庫結構")
    p = sub.add_parser("create-user", help="建立使用者")
    p.add_argument("username")
    p.add_argument("--display-name", default="")
    p.add_argument("--admin", action="store_true", help="管理員：只能進 /admin，不能記帳")
    p = sub.add_parser("set-password", help="重設密碼")
    p.add_argument("username")
    sub.add_parser("backup", help="備份資料庫")
    sub.add_parser("init-demo", help="在目前的資料庫建立示範帳號與示範資料（給 ./start.sh --demo 用）")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "migrate":
            migrate()
            print("資料庫已是最新結構")
        elif args.cmd == "create-user":
            with session_factory()() as db:
                user = user_svc.create_user(
                    db, args.username, _ask_password(), args.display_name, is_admin=args.admin
                )
            print(f"已建立管理員 {user.username}" if user.is_admin else f"已建立使用者 {user.username}（含預設分類）")
        elif args.cmd == "set-password":
            with session_factory()() as db:
                user = user_svc.get_by_username(db, args.username)
                if user is None:
                    raise ServiceError(f"找不到使用者 {args.username}")
                user_svc.set_password(db, user, _ask_password())
            print("密碼已更新")
        elif args.cmd == "init-demo":
            from app.services import demo

            if not get_settings().demo_mode:
                raise ServiceError("只能在示範模式執行（FINANCE_DEMO_MODE=true），避免把假資料寫進真正的資料庫")
            with session_factory()() as db:
                user = user_svc.get_by_username(db, demo.DEMO_USERNAME)
                if user is None:
                    user = user_svc.create_user(db, demo.DEMO_USERNAME, demo.DEMO_PASSWORD, "示範")
                    stats = demo.generate(db, user.id)
                    print(f"已建立示範資料：{stats.accounts} 個帳戶、{stats.transactions} 筆紀錄")
        elif args.cmd == "backup":
            s = get_settings()
            target = backup_database(s.database_path, s.backup_dir, s.backup_keep)
            print(f"已備份到 {target}")
    except ServiceError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
