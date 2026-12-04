"""教师画像通过状态。

每位教师只有一个“是否通过”标记，默认未通过。管理员在教师列表中可以
切换状态；记录更新人与更新时间。数据保存在 SQLite 中，默认位于
``<workspace>/runtime/reviews/teacher_status.db``。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS teacher_status (
    teacher TEXT PRIMARY KEY,
    approved INTEGER NOT NULL DEFAULT 0,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
"""


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "teacher": row["teacher"],
        "approved": bool(row["approved"]),
        "updated_by": row["updated_by"],
        "updated_at": _iso(row["updated_at"]),
    }


class TeacherStatusStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            path.chmod(mode)
        except OSError:
            pass

    def _init_db(self) -> None:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(_SCHEMA)
                conn.commit()
            finally:
                conn.close()
        self._chmod(self.db_path.parent, 0o700)
        self._chmod(self.db_path, 0o600)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            with self._lock:
                yield conn
                conn.commit()
        finally:
            conn.close()

    def get(self, teacher: str) -> dict[str, Any]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM teacher_status WHERE teacher = ?", (teacher,)
            ).fetchone()
        if row is not None:
            return _public(row)
        return {
            "teacher": teacher,
            "approved": False,
            "updated_by": "",
            "updated_at": "",
        }

    def statuses(self) -> dict[str, dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM teacher_status").fetchall()
        return {row["teacher"]: _public(row) for row in rows}

    def delete(self, teacher: str) -> bool:
        """删除某教师的通过状态；返回是否确有记录被删除。"""
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM teacher_status WHERE teacher = ?", (teacher,)
            )
        return cursor.rowcount > 0

    def set_status(
        self, teacher: str, approved: bool, *, updated_by: str = ""
    ) -> dict[str, Any]:
        now = time.time()
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO teacher_status
                    (teacher, approved, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(teacher) DO UPDATE SET
                    approved = excluded.approved,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (
                    str(teacher or "").strip(),
                    1 if approved else 0,
                    str(updated_by or "")[:64],
                    now,
                ),
            )
        return self.get(teacher)
