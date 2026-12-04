"""报告版本历史（类似 Git 的追加式快照）。

每次保存都会生成新版本，不覆盖旧版本；恢复旧版本也会生成一个新版本。
内容直接存放在 SQLite 中，默认数据库位于
``<workspace>/runtime/reports/versions.db``。作者由服务端会话强制写入，
不接受客户端伪造。
"""
from __future__ import annotations

import difflib
import hashlib
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

MAX_CONTENT = 500_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    author TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'edit',
    parent_version INTEGER NOT NULL DEFAULT 0,
    ip TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(teacher, version)
);
CREATE INDEX IF NOT EXISTS idx_report_versions_teacher
    ON report_versions(teacher, version DESC);
"""


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _hash(content: str) -> str:
    return hashlib.sha256(str(content).encode("utf-8")).hexdigest()


def _public(row: sqlite3.Row, *, include_content: bool = False) -> dict[str, Any]:
    item = {
        "id": int(row["id"]),
        "teacher": row["teacher"],
        "version": int(row["version"]),
        "content_hash": row["content_hash"],
        "author": row["author"],
        "message": row["message"],
        "kind": row["kind"],
        "parent_version": int(row["parent_version"] or 0),
        "created_at": _iso(row["created_at"]),
        "chars": len(row["content"]),
    }
    if include_content:
        item["content"] = row["content"]
    return item


class ReportVersionStore:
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

    def latest(self, teacher: str) -> dict[str, Any] | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM report_versions WHERE teacher = ? "
                "ORDER BY version DESC LIMIT 1",
                (str(teacher),),
            ).fetchone()
        return _public(row, include_content=True) if row is not None else None

    def list(self, teacher: str, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(2000, int(limit)))
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM report_versions WHERE teacher = ? "
                "ORDER BY version DESC LIMIT ?",
                (str(teacher), limit),
            ).fetchall()
        return [_public(row) for row in rows]

    def list_all(self, limit: int = 300) -> list[dict[str, Any]]:
        """All teachers' version metadata, newest first (admin activity view)."""
        limit = max(1, min(2000, int(limit)))
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT id, teacher, version, content_hash, author, message,
                       kind, parent_version, created_at, LENGTH(content) AS chars
                FROM report_versions
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "teacher": row["teacher"],
                "version": int(row["version"]),
                "content_hash": row["content_hash"],
                "author": row["author"],
                "message": row["message"],
                "kind": row["kind"],
                "parent_version": int(row["parent_version"] or 0),
                "created_at": _iso(row["created_at"]),
                "chars": int(row["chars"] or 0),
            }
            for row in rows
        ]

    def summary_by_author(self) -> dict[str, dict[str, Any]]:
        """Version counts and latest activity grouped by author username."""
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT author, COUNT(*) AS versions,
                       COUNT(DISTINCT teacher) AS teachers,
                       MAX(created_at) AS last_at
                FROM report_versions
                GROUP BY author
                """
            ).fetchall()
        return {
            str(row["author"]): {
                "versions": int(row["versions"] or 0),
                "teachers": int(row["teachers"] or 0),
                "last_at": _iso(row["last_at"]),
            }
            for row in rows
        }

    def delete_for_teacher(self, teacher: str) -> int:
        """删除某位教师的全部版本；由管理员删除教师画像时调用。"""
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM report_versions WHERE teacher = ?", (str(teacher),)
            )
            return int(cursor.rowcount or 0)

    def get(self, teacher: str, version: int) -> dict[str, Any] | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM report_versions WHERE teacher = ? AND version = ?",
                (str(teacher), int(version)),
            ).fetchone()
        return _public(row, include_content=True) if row is not None else None

    def ensure_initialized(
        self, teacher: str, content: str, *, author: str = "system"
    ) -> dict[str, Any]:
        """没有历史时，把当前报告固化为第 1 版。"""
        with self._lock:
            existing = self.latest(teacher)
            if existing is not None:
                return existing
            return self.save(
                teacher,
                content,
                author=author,
                message="初始版本",
                kind="initial",
            )

    def save(
        self,
        teacher: str,
        content: str,
        *,
        author: str,
        message: str = "",
        kind: str = "edit",
        parent_version: int = 0,
        ip: str = "",
    ) -> dict[str, Any]:
        teacher = str(teacher or "").strip()
        content = str(content or "")
        author = str(author or "").strip() or "unknown"
        if not teacher:
            raise ValueError("缺少教师姓名")
        if not content.strip():
            raise ValueError("报告内容不能为空")
        if len(content) > MAX_CONTENT:
            raise ValueError(f"报告内容过长（最多 {MAX_CONTENT} 字）")
        message = str(message or "").strip()[:2000]
        kind = str(kind or "edit").strip().lower()
        if kind not in ("initial", "edit", "ai", "restore", "suggestion"):
            kind = "edit"
        now = time.time()
        digest = _hash(content)
        with self._db() as conn:
            row = conn.execute(
                "SELECT version FROM report_versions WHERE teacher = ? "
                "ORDER BY version DESC LIMIT 1",
                (teacher,),
            ).fetchone()
            parent = int(parent_version or (row["version"] if row else 0))
            next_version = (int(row["version"]) + 1) if row else 1
            cursor = conn.execute(
                """
                INSERT INTO report_versions
                    (teacher, version, content, content_hash, author, message,
                     kind, parent_version, ip, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    teacher,
                    next_version,
                    content,
                    digest,
                    author[:80],
                    message,
                    kind,
                    parent,
                    str(ip or "")[:64],
                    now,
                ),
            )
            version_id = int(cursor.lastrowid)
        return {
            "id": version_id,
            "teacher": teacher,
            "version": next_version,
            "content_hash": digest,
            "author": author[:80],
            "message": message,
            "kind": kind,
            "parent_version": parent,
            "created_at": _iso(now),
            "chars": len(content),
        }

    def diff(
        self, teacher: str, from_version: int, to_version: int
    ) -> dict[str, Any]:
        left = self.get(teacher, from_version)
        right = self.get(teacher, to_version)
        if left is None or right is None:
            raise ValueError("版本不存在")
        diff_text = "".join(
            difflib.unified_diff(
                str(left["content"]).splitlines(keepends=True),
                str(right["content"]).splitlines(keepends=True),
                fromfile=f"v{left['version']}",
                tofile=f"v{right['version']}",
                lineterm="\n",
            )
        )
        if len(diff_text) > 200_000:
            diff_text = diff_text[:200_000] + "\n...（差异过长，已截断）"
        return {
            "from": _public_from_dict(left),
            "to": _public_from_dict(right),
            "diff": diff_text,
        }


def _public_from_dict(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "content"}
