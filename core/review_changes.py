"""审核修改建议：存储、状态流转与报告应用。

审核员在对比页提交针对 ``output/<teacher>_final_report.md`` 的修改建议；
管理员审核通过后，服务端把修改应用到报告文件。支持两种修改方式：

- ``append``：在报告末尾追加一段修订内容；
- ``replace``：把报告中的 ``old_text`` 精确替换为 ``new_text``，要求原文
  在报告中恰好出现一次，避免误改。

状态流转：``pending`` -> ``applied``（管理员通过并应用）或 ``rejected``
（管理员拒绝）。状态更新使用 ``WHERE status = 'pending'`` 的条件更新，
避免并发下重复应用。应用前会在备份目录保留一份报告原文。

数据库默认位于 ``<workspace>/runtime/reviews/changes.db``；时间戳以 UTC
epoch 秒存储，返回时转换为 ISO 字符串。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

MODES = ("append", "replace")
STATUSES = ("pending", "applied", "rejected")
MAX_TEXT = 20000
MAX_REASON = 2000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher TEXT NOT NULL,
    author TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    user_id INTEGER NOT NULL DEFAULT 0,
    ip TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'append',
    old_text TEXT NOT NULL DEFAULT '',
    new_text TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at REAL NOT NULL DEFAULT 0,
    applied_at REAL NOT NULL DEFAULT 0,
    review_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_review_changes_teacher
    ON review_changes(teacher, created_at);
CREATE INDEX IF NOT EXISTS idx_review_changes_status
    ON review_changes(status, created_at);
"""


class ReviewChangeError(Exception):
    """修改建议无法提交或应用（状态冲突、原文不匹配等）。"""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "teacher": row["teacher"],
        "author": row["author"],
        "username": row["username"],
        "mode": row["mode"],
        "old_text": row["old_text"],
        "new_text": row["new_text"],
        "reason": row["reason"],
        "status": row["status"],
        "created_at": _iso(row["created_at"]),
        "reviewed_by": row["reviewed_by"],
        "reviewed_at": _iso(row["reviewed_at"]),
        "applied_at": _iso(row["applied_at"]),
        "review_note": row["review_note"],
    }


class ReviewChangeStore:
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

    # -- 提交与查询 -------------------------------------------------------

    def add(
        self,
        teacher: str,
        author: str,
        *,
        mode: str,
        new_text: str,
        old_text: str = "",
        reason: str = "",
        username: str = "",
        user_id: int = 0,
        ip: str = "",
    ) -> dict[str, Any]:
        author = str(author or "").strip()[:80] or "审核员"
        mode = str(mode or "append").strip().lower()
        if mode not in MODES:
            raise ReviewChangeError("修改方式只能是追加或替换", status_code=400)
        new_text = str(new_text or "").strip()
        if not new_text:
            raise ReviewChangeError("修改内容不能为空", status_code=400)
        if len(new_text) > MAX_TEXT:
            raise ReviewChangeError(
                f"修改内容过长（最多 {MAX_TEXT} 字）", status_code=400
            )
        old_text = str(old_text or "").strip() if mode == "replace" else ""
        if mode == "replace":
            if not old_text:
                raise ReviewChangeError("替换模式需要填写报告中的原文", status_code=400)
            if len(old_text) > MAX_TEXT:
                raise ReviewChangeError(
                    f"原文片段过长（最多 {MAX_TEXT} 字）", status_code=400
                )
            if old_text == new_text:
                raise ReviewChangeError("原文与修改内容相同", status_code=400)
        reason = str(reason or "").strip()
        if len(reason) > MAX_REASON:
            raise ReviewChangeError(
                f"修改说明过长（最多 {MAX_REASON} 字）", status_code=400
            )
        now = time.time()
        with self._db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO review_changes
                    (teacher, author, username, user_id, ip, mode, old_text,
                     new_text, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    teacher,
                    author,
                    str(username or "")[:64],
                    int(user_id or 0),
                    str(ip or "")[:64],
                    mode,
                    old_text,
                    new_text,
                    reason,
                    now,
                ),
            )
            change_id = int(cursor.lastrowid)
        change = self.get(change_id)
        assert change is not None
        return change

    def get(self, change_id: int) -> dict[str, Any] | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM review_changes WHERE id = ?", (int(change_id),)
            ).fetchone()
        return _public(row) if row is not None else None

    def list_for_teacher(
        self, teacher: str, limit: int = 200
    ) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT * FROM review_changes
                WHERE teacher = ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (teacher, limit),
            ).fetchall()
        return [_public(row) for row in rows]

    def delete_for_teacher(self, teacher: str) -> int:
        """删除某教师的全部修改建议；返回删除条数。"""
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM review_changes WHERE teacher = ?", (teacher,)
            )
        return int(cursor.rowcount or 0)

    def list_changes(
        self, status: str = "pending", limit: int = 200
    ) -> list[dict[str, Any]]:
        status = str(status or "pending").strip().lower()
        if status != "all" and status not in STATUSES:
            raise ReviewChangeError("状态取值不合法", status_code=400)
        limit = max(1, min(1000, int(limit)))
        sql = "SELECT * FROM review_changes"
        params: list[Any] = []
        if status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self._db() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [_public(row) for row in rows]

    def count_pending(self, teacher: str | None = None) -> int:
        with self._db() as conn:
            if teacher:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM review_changes "
                    "WHERE status = 'pending' AND teacher = ?",
                    (teacher,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM review_changes "
                    "WHERE status = 'pending'"
                ).fetchone()
        return int(row["n"] if row else 0)

    # -- 审核（管理员） ---------------------------------------------------

    def reject(
        self, change_id: int, *, admin: str, note: str = ""
    ) -> dict[str, Any]:
        note = str(note or "").strip()[:MAX_REASON]
        now = time.time()
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM review_changes WHERE id = ?", (int(change_id),)
            ).fetchone()
            if row is None:
                raise ReviewChangeError("修改建议不存在", status_code=404)
            if row["status"] != "pending":
                raise ReviewChangeError("该修改建议已处理", status_code=409)
            cursor = conn.execute(
                """
                UPDATE review_changes
                SET status = 'rejected', reviewed_by = ?, reviewed_at = ?,
                    review_note = ?
                WHERE id = ? AND status = 'pending'
                """,
                (str(admin or "")[:64], now, note, int(change_id)),
            )
            if cursor.rowcount != 1:
                raise ReviewChangeError("该修改建议已处理", status_code=409)
        change = self.get(change_id)
        assert change is not None
        return change

    def apply(
        self,
        change_id: int,
        *,
        report_path: str | Path,
        admin: str,
        backup_dir: str | Path | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """管理员通过并应用修改；成功后报告文件已被更新。

        - 仅 ``pending`` 状态可应用；
        - 替换模式要求 ``old_text`` 在报告中恰好出现一次；
        - 写入前在 ``backup_dir`` 保存一份原报告。
        """
        report_path = Path(report_path)
        note = str(note or "").strip()[:MAX_REASON]
        now = time.time()
        with self._lock:
            if not report_path.is_file():
                raise ReviewChangeError("报告尚未生成，无法应用修改", status_code=404)
            original = report_path.read_text(encoding="utf-8", errors="replace")
            with self._db() as conn:
                row = conn.execute(
                    "SELECT * FROM review_changes WHERE id = ?", (int(change_id),)
                ).fetchone()
                if row is None:
                    raise ReviewChangeError("修改建议不存在", status_code=404)
                if row["status"] != "pending":
                    raise ReviewChangeError("该修改建议已处理", status_code=409)

                mode = row["mode"]
                new_text = row["new_text"]
                if mode == "replace":
                    old_text = row["old_text"]
                    occurrences = original.count(old_text)
                    if occurrences == 0:
                        raise ReviewChangeError(
                            "报告中未找到原文片段，报告可能已更新，请重新提交",
                            status_code=409,
                        )
                    if occurrences > 1:
                        raise ReviewChangeError(
                            f"原文片段在报告中出现 {occurrences} 次，"
                            "请提供更精确的片段",
                            status_code=409,
                        )
                    updated = original.replace(old_text, new_text, 1)
                else:
                    stamp = datetime.fromtimestamp(now, timezone.utc).strftime(
                        "%Y-%m-%d"
                    )
                    updated = (
                        original.rstrip()
                        + f"\n\n---\n\n## 审核修订（{stamp}）\n\n"
                        + new_text
                        + "\n"
                    )

                backup_path = ""
                if backup_dir is not None:
                    directory = Path(backup_dir)
                    directory.mkdir(parents=True, exist_ok=True)
                    self._chmod(directory, 0o700)
                    stamp = datetime.fromtimestamp(now, timezone.utc).strftime(
                        "%Y%m%d-%H%M%S"
                    )
                    target = directory / (
                        f"{row['teacher']}-{int(change_id)}-{stamp}.md"
                    )
                    target.write_text(original, encoding="utf-8")
                    self._chmod(target, 0o600)
                    backup_path = str(target)

                tmp = report_path.with_name(
                    f".{report_path.name}.{os.getpid()}.{int(now * 1000)}.tmp"
                )
                try:
                    tmp.write_text(updated, encoding="utf-8")
                    os.replace(tmp, report_path)
                finally:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)

                cursor = conn.execute(
                    """
                    UPDATE review_changes
                    SET status = 'applied', reviewed_by = ?, reviewed_at = ?,
                        applied_at = ?, review_note = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (str(admin or "")[:64], now, now, note, int(change_id)),
                )
                if cursor.rowcount != 1:
                    raise ReviewChangeError("该修改建议已处理", status_code=409)
        change = self.get(change_id)
        assert change is not None
        change["backup_path"] = backup_path
        return change
