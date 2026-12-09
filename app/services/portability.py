"""匯出／匯入某個使用者的全部資料，以及匯入前的留存（可以還原）。

匯出檔是 JSON：每張有 user_id 的資料表各一份列表，外加使用者的個人設定。
匯入是「整個取代」，編號（id）會重新分配，外鍵照新的編號對回去，所以可以匯入到另一套系統、另一個帳號。

版本：每個使用者可以有多份資料（版本），各有一個標籤，同一時間只有一份「使用中」。
- 匯入：目前的資料存回它自己的版本（第一次匯入時建立「原本的資料」），匯入的資料成為新版本並切換過去
- 切換：目前的資料存回它自己的版本，再載入選的那份。不會多出新的版本
版本存在 backups/user-versions/<資料庫檔名>/u<id>/：每份一個 JSON，index.json 記標籤與哪份使用中。
"""

import datetime as dt
import json
import re
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app import __version__
from app.config import get_settings
from app.db import Base
from app.models import User
from app.services.common import ServiceError

FORMAT = "finance-tracker-export"
FORMAT_VERSION = 1
MAX_VERSIONS = 20
_SKIP_COLUMNS = {"id", "user_id"}


def _user_tables() -> list[sa.Table]:
    """有 user_id 的資料表，照外鍵相依排序（被參照的在前）。"""
    return [t for t in Base.metadata.sorted_tables if "user_id" in t.c]


def _to_json(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _from_json(col: sa.Column, value):
    if value is None:
        return None
    try:
        py = col.type.python_type
    except NotImplementedError:
        return value
    if py is dt.datetime and isinstance(value, str):
        return dt.datetime.fromisoformat(value)
    if py is dt.date and isinstance(value, str):
        return dt.date.fromisoformat(value)
    if py is Decimal:
        return Decimal(str(value))
    return value


def export_user(db: Session, user_id: int) -> dict:
    user = db.get(User, user_id)
    tables = {}
    for t in _user_tables():
        rows = db.execute(sa.select(t).where(t.c.user_id == user_id).order_by(t.c.id)).mappings()
        tables[t.name] = [
            {k: _to_json(v) for k, v in row.items() if k != "user_id"} for row in rows
        ]
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "app_version": __version__,
        "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
        "user": {"display_name": user.display_name, "preferences": user.preferences},
        "tables": tables,
    }


def counts(data: dict) -> dict[str, int]:
    return {name: len(rows) for name, rows in data.get("tables", {}).items() if rows}


def parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ServiceError("檔案不是有效的匯出檔（JSON 格式錯誤）") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ServiceError("這不是記帳本的匯出檔")
    if data.get("format_version", 0) > FORMAT_VERSION:
        raise ServiceError("這份匯出檔來自較新的版本，請先更新這套系統")
    if not isinstance(data.get("tables"), dict):
        raise ServiceError("匯出檔缺少資料")
    return data


def _replace(db: Session, user_id: int, data: dict) -> None:
    tables = _user_tables()
    for t in reversed(tables):
        db.execute(sa.delete(t).where(t.c.user_id == user_id))

    id_map: dict[str, dict[int, int]] = {t.name: {} for t in tables}
    pending: list[tuple[sa.Table, int, str, str, int]] = []  # 目標還沒插入的外鍵，最後補
    for t in tables:
        fks = {}
        for col in t.c:
            for fk in col.foreign_keys:
                if fk.column.table.name in id_map:
                    fks[col.name] = fk.column.table.name
        for row in data["tables"].get(t.name, []):
            values = {}
            for col in t.c:
                if col.name in _SKIP_COLUMNS or col.name not in row:
                    continue
                values[col.name] = _from_json(col, row[col.name])
            later = {}
            for name, target in fks.items():
                old = values.get(name)
                if old is None:
                    continue
                if old in id_map[target]:
                    values[name] = id_map[target][old]
                else:  # 自己參照自己（例如子分類）或循環，先留空
                    values[name] = None
                    later[name] = (target, old)
            new_id = db.execute(sa.insert(t).values(user_id=user_id, **values)).inserted_primary_key[0]
            if "id" in row:
                id_map[t.name][row["id"]] = new_id
            for name, (target, old) in later.items():
                pending.append((t, new_id, name, target, old))
    for t, new_id, name, target, old in pending:
        if old not in id_map[target]:
            raise ServiceError(f"匯出檔資料不完整：{t.name}.{name} 參照不到 {target} #{old}")
        db.execute(sa.update(t).where(t.c.id == new_id).values({name: id_map[target][old]}))

    user = db.get(User, user_id)
    prefs = (data.get("user") or {}).get("preferences")
    if isinstance(prefs, str):
        user.preferences = prefs


# ── 版本 ──

_VERSION_ID = re.compile(r"^\d{8}-\d{6}-\d{6}$")


def _version_dir(user_id: int) -> Path:
    # 依資料庫檔名分開：示範模式（demo.db）和真正的資料庫共用 backups/，使用者編號會重複
    s = get_settings()
    return s.backup_dir / "user-versions" / s.database_path.stem / f"u{user_id}"


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _load_index(user_id: int) -> dict:
    path = _version_dir(user_id) / "index.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"active": None, "versions": {}}


def _save_index(user_id: int, index: dict) -> None:
    d = _version_dir(user_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


def _write_version(user_id: int, vid: str, data: dict) -> None:
    d = _version_dir(user_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{vid}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _new_id(index: dict) -> str:
    vid = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    while vid in index["versions"]:  # 同一微秒內連續建立
        vid = vid[:-6] + f"{int(vid[-6:]) + 1:06d}"
    return vid


def _check_id(index: dict, vid: str) -> None:
    if not _VERSION_ID.match(vid) or vid not in index["versions"]:
        raise ServiceError("找不到這個版本")


def _store_current(db: Session, user_id: int, index: dict) -> None:
    """把目前的資料存回使用中的版本；還沒有版本時建立「原本的資料」。"""
    data = export_user(db, user_id)
    vid = index["active"]
    if vid not in index["versions"]:
        vid = _new_id(index)
        index["versions"][vid] = {"label": "原本的資料", "created_at": _now()}
        index["active"] = vid
    index["versions"][vid]["saved_at"] = _now()
    index["versions"][vid]["counts"] = counts(data)
    _write_version(user_id, vid, data)


def _prune(user_id: int, index: dict) -> None:
    extra = len(index["versions"]) - MAX_VERSIONS
    for vid in sorted(index["versions"]):
        if extra <= 0:
            break
        if vid == index["active"]:
            continue
        index["versions"].pop(vid)
        (_version_dir(user_id) / f"{vid}.json").unlink(missing_ok=True)
        extra -= 1


def _apply(db: Session, user_id: int, data: dict) -> None:
    try:
        _replace(db, user_id, data)
        db.commit()
    except ServiceError:
        db.rollback()
        raise
    except (sa.exc.SQLAlchemyError, ValueError, TypeError, KeyError, AttributeError) as exc:
        db.rollback()
        raise ServiceError(f"載入失敗，資料沒有變動（{type(exc).__name__}）") from exc


def list_versions(user_id: int) -> list[dict]:
    index = _load_index(user_id)
    result = []
    for vid, meta in sorted(index["versions"].items(), reverse=True):
        c = meta.get("counts", {})
        result.append({
            "id": vid,
            "label": meta.get("label", ""),
            "created_at": dt.datetime.fromisoformat(meta["created_at"]),
            "saved_at": dt.datetime.fromisoformat(meta["saved_at"]) if meta.get("saved_at") else None,
            "active": vid == index["active"],
            "transactions": c.get("transactions", 0),
            "rows": sum(c.values()),
        })
    return result


def import_user(db: Session, user_id: int, data: dict, label: str) -> str:
    """目前的資料存回它的版本，匯入的資料成為新版本並切換過去。回傳新版本 id。"""
    index = _load_index(user_id)
    _store_current(db, user_id, index)
    _apply(db, user_id, data)
    vid = _new_id(index)
    index["versions"][vid] = {"label": label.strip() or "匯入的資料", "created_at": _now(), "saved_at": _now(),
                              "counts": counts(data)}
    _write_version(user_id, vid, data)
    index["active"] = vid
    _prune(user_id, index)
    _save_index(user_id, index)
    return vid


def switch_version(db: Session, user_id: int, vid: str) -> None:
    """改用另一個版本：目前的資料先存回自己的版本，再載入選的那份。"""
    index = _load_index(user_id)
    _check_id(index, vid)
    if vid == index["active"]:
        return
    path = _version_dir(user_id) / f"{vid}.json"
    if not path.exists():
        raise ServiceError("這個版本的檔案不見了")
    data = parse(path.read_bytes())
    _store_current(db, user_id, index)
    _apply(db, user_id, data)
    index["active"] = vid
    _save_index(user_id, index)


def rename_version(user_id: int, vid: str, label: str) -> None:
    index = _load_index(user_id)
    _check_id(index, vid)
    label = label.strip()
    if not label:
        raise ServiceError("請輸入標籤")
    index["versions"][vid]["label"] = label[:40]
    _save_index(user_id, index)


def delete_version(user_id: int, vid: str) -> None:
    index = _load_index(user_id)
    _check_id(index, vid)
    if vid == index["active"]:
        raise ServiceError("使用中的版本不能刪除")
    index["versions"].pop(vid)
    (_version_dir(user_id) / f"{vid}.json").unlink(missing_ok=True)
    _save_index(user_id, index)


def export_filename(user: User) -> str:
    return f"finance-export-{user.username}-{dt.date.today():%Y%m%d}.json"
