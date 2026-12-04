"""Persistent AI co-edit usage ledger and monthly quota accounting.

Each call to the report editor's AI co-edit endpoint is recorded with the
authenticated username, teacher, model, duration and token counts.  Storage
uses a small SQLite database under ``<workspace>/runtime/ai/usage.db``; the
admin activity page reads it to show each user's monthly quota consumption.

Timestamps are stored as UTC epoch seconds.  Display code converts them to
China Standard Time.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .time_display import CHINA_TZ

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    teacher TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT 'report_edit',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'success',
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    output_chars INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_user_time
    ON ai_usage(username, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_usage_time
    ON ai_usage(created_at DESC);
"""


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def month_start_epoch(now: float | None = None) -> float:
    """Epoch seconds for the start of the current month in China time."""
    current = datetime.fromtimestamp(
        time.time() if now is None else float(now), timezone.utc
    ).astimezone(CHINA_TZ)
    return datetime(
        current.year, current.month, 1, tzinfo=CHINA_TZ
    ).timestamp()


class AIUsageStore:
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

    def record(
        self,
        username: str,
        *,
        teacher: str = "",
        action: str = "report_edit",
        model: str = "",
        status: str = "success",
        prompt_chars: int = 0,
        output_chars: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        duration_ms: int = 0,
        error: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        username = str(username or "").strip()[:64] or "unknown"
        teacher = str(teacher or "").strip()[:200]
        action = str(action or "report_edit").strip()[:40] or "report_edit"
        model = str(model or "").strip()[:200]
        status = str(status or "success").strip()[:20] or "success"
        prompt_tokens = max(0, int(prompt_tokens or 0))
        completion_tokens = max(0, int(completion_tokens or 0))
        total_tokens = max(0, int(total_tokens or 0))
        if not total_tokens:
            total_tokens = prompt_tokens + completion_tokens
        with self._db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO ai_usage
                    (username, teacher, action, model, status, prompt_chars,
                     output_chars, prompt_tokens, completion_tokens,
                     total_tokens, duration_ms, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    username,
                    teacher,
                    action,
                    model,
                    status,
                    max(0, int(prompt_chars or 0)),
                    max(0, int(output_chars or 0)),
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    max(0, int(duration_ms or 0)),
                    str(error or "")[:1000],
                    now,
                ),
            )
            record_id = int(cursor.lastrowid)
        return {
            "id": record_id,
            "username": username,
            "teacher": teacher,
            "action": action,
            "model": model,
            "status": status,
            "total_tokens": total_tokens,
            "duration_ms": max(0, int(duration_ms or 0)),
            "created_at": _iso(now),
        }

    def count_for_user(self, username: str, *, since: float = 0) -> int:
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ai_usage "
                "WHERE username = ? COLLATE NOCASE AND created_at >= ?",
                (str(username or ""), float(since or 0)),
            ).fetchone()
        return int(row["n"] if row else 0)

    def summary_by_user(self, *, since: float = 0) -> dict[str, dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT username,
                       COUNT(*) AS requests,
                       SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success,
                       SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS failed,
                       SUM(total_tokens) AS total_tokens,
                       MAX(created_at) AS last_at
                FROM ai_usage
                WHERE created_at >= ?
                GROUP BY username
                """,
                (float(since or 0),),
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            result[str(row["username"])] = {
                "requests": int(row["requests"] or 0),
                "success": int(row["success"] or 0),
                "failed": int(row["failed"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "last_at": _iso(row["last_at"]),
            }
        return result

    def list_recent(self, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT id, username, teacher, action, model, status,
                       prompt_chars, output_chars, prompt_tokens,
                       completion_tokens, total_tokens, duration_ms, error,
                       created_at
                FROM ai_usage
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "username": row["username"],
                "teacher": row["teacher"],
                "action": row["action"],
                "model": row["model"],
                "status": row["status"],
                "prompt_chars": int(row["prompt_chars"] or 0),
                "output_chars": int(row["output_chars"] or 0),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "duration_ms": int(row["duration_ms"] or 0),
                "error": row["error"],
                "created_at": _iso(row["created_at"]),
            }
            for row in rows
        ]

    def delete_for_user(self, username: str) -> int:
        """Remove usage rows when an account is deleted."""
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM ai_usage WHERE username = ? COLLATE NOCASE",
                (str(username or ""),),
            )
        return int(cursor.rowcount or 0)
