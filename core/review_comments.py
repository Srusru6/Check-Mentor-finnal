"""审核意见存储。

审核意见按教师保存在独立的 SQLite 库中，默认位于
``<workspace>/runtime/reviews/comments.db``。写操作串行化；时间戳以 UTC
epoch 秒存储，返回时转换为 ISO 字符串。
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
CREATE TABLE IF NOT EXISTS review_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher TEXT NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    user_id INTEGER NOT NULL DEFAULT 0,
    ip TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_comments_teacher
    ON review_comments(teacher, created_at);
"""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


class ReviewCommentStore:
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

    def add(
        self,
        teacher: str,
        author: str,
        body: str,
        *,
        username: str = "",
        user_id: int = 0,
        ip: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        with self._db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO review_comments
                    (teacher, author, body, username, user_id, ip, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    teacher,
                    author,
                    body,
                    str(username or "")[:64],
                    int(user_id or 0),
                    str(ip or "")[:64],
                    now,
                ),
            )
            comment_id = int(cursor.lastrowid)
        return {
            "id": comment_id,
            "teacher": teacher,
            "author": author,
            "body": body,
            "username": str(username or ""),
            "created_at": _iso(now),
        }

    def list(self, teacher: str, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT id, teacher, author, body, username, created_at
                FROM review_comments
                WHERE teacher = ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (teacher, limit),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "teacher": row["teacher"],
                "author": row["author"],
                "body": row["body"],
                "username": row["username"],
                "created_at": _iso(row["created_at"]),
            }
            for row in rows
        ]

    def count(self, teacher: str) -> int:
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM review_comments WHERE teacher = ?",
                (teacher,),
            ).fetchone()
        return int(row["n"] if row else 0)

    def summary_by_actor(self) -> dict[str, dict[str, Any]]:
        """Comment counts grouped by authenticated username (admin view)."""
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(username, ''), author) AS actor,
                       COUNT(*) AS comments, MAX(created_at) AS last_at
                FROM review_comments
                GROUP BY actor
                """
            ).fetchall()
        return {
            str(row["actor"]): {
                "comments": int(row["comments"] or 0),
                "last_at": _iso(row["last_at"]),
            }
            for row in rows
        }

    def delete_for_teacher(self, teacher: str) -> int:
        """删除某教师的全部审核意见；返回删除条数。"""
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM review_comments WHERE teacher = ?", (teacher,)
            )
        return int(cursor.rowcount or 0)
