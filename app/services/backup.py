"""資料庫備份：用 SQLite 的 backup API 產生一致的快照，再刪掉過舊的備份。

不要直接複製正在使用中的 .db 檔，可能會複製到寫到一半的資料。
"""

import datetime as dt
import sqlite3
from pathlib import Path


def backup_database(db_path: Path, backup_dir: Path, keep: int = 30) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"finance-{stamp}.db"
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(target)
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()

    snapshots = sorted(backup_dir.glob("finance-*.db"))
    for old in snapshots[:-keep] if keep > 0 else []:
        old.unlink()
    return target
