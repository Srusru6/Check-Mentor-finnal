"""登录认证与访问控制核心。

设计目标（面向公网部署）：

- **会话登录**：服务端保存会话，浏览器仅持有随机 Session Cookie；
  数据库里只存令牌的 SHA-256 摘要，Cookie 设置 HttpOnly / SameSite / Secure。
- **强口令哈希**：标准库 ``hashlib.scrypt`` 加盐哈希，不保存明文，也不依赖
  额外第三方库；参数随哈希一起存储，旧哈希可在登录成功后自动升级。
- **双因素**：可选 TOTP（RFC 6238），每个用户独立密钥，防重放。
- **暴力破解防护**：账号失败锁定 + 按 IP 的登录失败限速，均持久化到 SQLite。
- **审计**：登录、登出、失败、锁定、用户管理等事件写入 ``audit.jsonl``，
  不记录密码、验证码或会话令牌。
- **命令行用户管理**：``python -m core.auth ...``，不开放 Web 注册。

数据库默认位于 ``<workspace>/runtime/auth/auth.db``。所有时间戳均为 UTC
epoch 秒，便于跨时区与重启后保持一致。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent

# 让 ``python -m core.auth`` 在没有显式 export 的情况下也能读到仓库根目录的
# .env（服务器/Docker 仍以进程环境变量为准）。python-dotenv 已是项目依赖。
try:  # pragma: no cover - 仅在缺少依赖时走降级分支
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
except Exception:
    pass

logger = logging.getLogger("check_mentor.auth")

SESSION_COOKIE = "cm_session"
LOGIN_CSRF_COOKIE = "cm_login_csrf"

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
TOTP_RE = re.compile(r"^\d{6}$")

PASSWORD_N = 2**15
PASSWORD_R = 8
PASSWORD_P = 1
PASSWORD_DKLEN = 32
PASSWORD_MAX_LENGTH = 1024


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


PASSWORD_MIN_LENGTH = _env_int("CHECK_MENTOR_PASSWORD_MIN_LENGTH", 12, 8)


# ---------------------------------------------------------------------------
# 时间与口令哈希
# ---------------------------------------------------------------------------


def _now() -> float:
    """当前 UTC epoch 秒；测试可 monkeypatch 该函数。"""
    return time.time()


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


def validate_username(username: str) -> str:
    username = str(username or "").strip()
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("用户名只能包含字母、数字、点、下划线、@ 和连字符，长度 1-64")
    return username


def validate_password(password: str) -> None:
    if not isinstance(password, str):
        raise ValueError("密码必须是字符串")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"密码至少需要 {PASSWORD_MIN_LENGTH} 个字符")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError("密码过长")
    if "\x00" in password:
        raise ValueError("密码包含非法字符")


def hash_password(
    password: str,
    *,
    n: int | None = None,
    r: int | None = None,
    p: int | None = None,
) -> str:
    """生成 ``scrypt$N$r$p$salt$hash`` 格式的加盐哈希。"""
    password = str(password)
    n = int(n or PASSWORD_N)
    r = int(r or PASSWORD_R)
    p = int(p or PASSWORD_P)
    if n < 2 or n & (n - 1):
        raise ValueError("scrypt N 必须是 2 的幂")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=PASSWORD_DKLEN,
        maxmem=256 * n * r,
    )
    return f"scrypt${n}${r}${p}${_b64e(salt)}${_b64e(derived)}"


def _parse_hash(encoded: str) -> tuple[int, int, int, bytes, bytes] | None:
    try:
        scheme, n_s, r_s, p_s, salt_s, digest_s = str(encoded).split("$", 5)
        if scheme != "scrypt":
            return None
        n, r, p = int(n_s), int(r_s), int(p_s)
        # 防止数据库被篡改后触发超大内存分配
        if n < 2 or n & (n - 1) or n > 2**18:
            return None
        if not (1 <= r <= 32) or not (1 <= p <= 16):
            return None
        salt = _b64d(salt_s)
        digest = _b64d(digest_s)
        if len(salt) < 8 or len(digest) < 16:
            return None
        return n, r, p, salt, digest
    except Exception:
        return None


def verify_password(password: str, encoded: str) -> bool:
    parsed = _parse_hash(encoded)
    if parsed is None:
        return False
    n, r, p, salt, expected = parsed
    try:
        derived = hashlib.scrypt(
            str(password).encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=256 * n * r,
        )
    except Exception:
        return False
    return hmac.compare_digest(derived, expected)


def needs_rehash(encoded: str) -> bool:
    parsed = _parse_hash(encoded)
    if parsed is None:
        return True
    n, r, p, _, _ = parsed
    return (n, r, p) != (PASSWORD_N, PASSWORD_R, PASSWORD_P)


_DUMMY_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None


def _dummy_hash() -> str:
    """未知用户也执行一次等价开销的哈希校验，降低用户名枚举风险。"""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        with _DUMMY_LOCK:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = hash_password(secrets.token_urlsafe(24))
    return _DUMMY_HASH


# ---------------------------------------------------------------------------
# TOTP（RFC 6238）
# ---------------------------------------------------------------------------


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_code(secret: str, step: int, digits: int = 6) -> str:
    padded = secret.strip().upper()
    padded += "=" * ((8 - len(padded) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, int(step).to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (
        ((digest[offset] & 0x7F) << 24)
        | (digest[offset + 1] << 16)
        | (digest[offset + 2] << 8)
        | digest[offset + 3]
    ) % (10**digits)
    return f"{value:0{digits}d}"


def verify_totp(
    secret: str,
    code: str,
    *,
    now: float | None = None,
    window: int = 1,
) -> int | None:
    """校验 TOTP，成功时返回匹配的时间步（用于防重放），失败返回 ``None``。"""
    code = re.sub(r"\s+", "", str(code or ""))
    if not TOTP_RE.fullmatch(code) or not secret:
        return None
    current = int((_now() if now is None else now) // 30)
    for delta in range(-window, window + 1):
        step = current + delta
        if step < 0:
            continue
        try:
            expected = _totp_code(secret, step)
        except Exception:
            return None
        if hmac.compare_digest(expected, code):
            return step
    return None


def otpauth_uri(username: str, secret: str, issuer: str = "Check-Mentor") -> str:
    issuer_part = quote(issuer, safe="")
    account_part = quote(username, safe="@._-")
    params = (
        f"secret={quote(secret, safe='')}"
        f"&issuer={quote(issuer, safe='')}"
        "&algorithm=SHA1&digits=6&period=30"
    )
    return f"otpauth://totp/{issuer_part}:{account_part}?{params}"


# ---------------------------------------------------------------------------
# 安全策略
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthPolicy:
    session_hours: float = 12.0
    idle_minutes: float = 30.0
    max_sessions: int = 5
    max_fails: int = 5
    lock_seconds: int = 900
    ip_max_fails: int = 20
    ip_window_seconds: int = 600

    @classmethod
    def from_env(cls) -> "AuthPolicy":
        return cls(
            session_hours=_env_float("CHECK_MENTOR_SESSION_HOURS", 12.0, 0.05),
            idle_minutes=_env_float("CHECK_MENTOR_SESSION_IDLE_MINUTES", 30.0, 0.5),
            max_sessions=_env_int("CHECK_MENTOR_MAX_SESSIONS", 5, 1),
            max_fails=_env_int("CHECK_MENTOR_LOGIN_MAX_FAILS", 5, 1),
            lock_seconds=_env_int("CHECK_MENTOR_LOGIN_LOCK_SECONDS", 900, 30),
            ip_max_fails=_env_int("CHECK_MENTOR_LOGIN_IP_MAX_FAILS", 20, 1),
            ip_window_seconds=_env_int("CHECK_MENTOR_LOGIN_IP_WINDOW_SECONDS", 600, 30),
        )


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str
    review_only: bool = False
    can_edit: bool = False


@dataclass(frozen=True)
class AuthSession:
    user: AuthUser
    csrf_token: str
    created_at: float
    last_seen: float
    expires_at: float


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    user: AuthUser | None = None
    error: str = ""
    retry_after: int = 0


# ---------------------------------------------------------------------------
# 存储层
# ---------------------------------------------------------------------------


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
    review_only INTEGER NOT NULL DEFAULT 0,
    can_edit INTEGER NOT NULL DEFAULT 0,
    totp_secret TEXT NOT NULL DEFAULT '',
    last_totp_step INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    expires_at REAL NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    success INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_ip ON login_attempts(ip, at);
CREATE INDEX IF NOT EXISTS idx_attempts_user ON login_attempts(username, at);
"""


class AuthStore:
    def __init__(self, db_path: str | Path, policy: AuthPolicy | None = None) -> None:
        self.db_path = Path(db_path).expanduser()
        self.policy = policy or AuthPolicy.from_env()
        self.audit_path = self.db_path.with_name("audit.jsonl")
        self._lock = threading.RLock()
        # scrypt 每次约几十 MB 内存；限制并发校验数量，避免登录请求耗尽内存。
        self._verify_slots = threading.BoundedSemaphore(2)
        self._init_db()

    # -- 基础设施 ---------------------------------------------------------

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            with self._lock:
                yield conn
                conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._chmod(self.db_path.parent, 0o700)
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(_SCHEMA)
                # 兼容已部署的旧库：review_only 是后加的列。
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(users)")
                }
                if "review_only" not in columns:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN review_only INTEGER NOT NULL DEFAULT 0"
                    )
                if "can_edit" not in columns:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN can_edit INTEGER NOT NULL DEFAULT 0"
                    )
                conn.commit()
            finally:
                conn.close()
        self._chmod(self.db_path, 0o600)
        self._chmod(self.audit_path, 0o600)

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def audit_event(
        self,
        event: str,
        username: str = "",
        ip: str = "",
        user_agent: str = "",
        **extra: Any,
    ) -> None:
        """公开的审计写入入口（Web 层记录登出等事件）。"""
        self._audit(event, username, ip, user_agent, **extra)

    def _audit(
        self,
        event: str,
        username: str = "",
        ip: str = "",
        user_agent: str = "",
        **extra: Any,
    ) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "username": str(username or "")[:64],
            "ip": str(ip or "")[:64],
            "user_agent": str(user_agent or "")[:200],
        }
        if extra:
            record.update(extra)
        try:
            fd = os.open(
                self.audit_path,
                os.O_APPEND | os.O_CREAT | os.O_WRONLY,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("无法写入审计日志: %s", self.audit_path, exc_info=True)

    # -- 用户 -------------------------------------------------------------

    def count_users(self) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"] if row else 0)

    def _user_row(self, username: str) -> sqlite3.Row | None:
        with self._db() as conn:
            return conn.execute(
                "SELECT * FROM users WHERE username = ?", (str(username or "").strip(),)
            ).fetchone()

    def user_exists(self, username: str) -> bool:
        return self._user_row(username) is not None

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "user",
        review_only: bool = False,
        can_edit: bool = False,
        totp_secret: str = "",
        last_totp_step: int = 0,
    ) -> AuthUser:
        username = validate_username(username)
        validate_password(password)
        if role not in ("admin", "user"):
            raise ValueError("角色只能是 admin 或 user")
        if review_only and role != "user":
            raise ValueError("审核账号必须是普通 user 角色")
        if review_only and can_edit:
            raise ValueError("只读审核账号不能同时拥有编辑权限")
        now = _now()
        password_hash = hash_password(password)
        try:
            with self._db() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO users
                        (username, password_hash, role, review_only, can_edit,
                         totp_secret, last_totp_step, disabled, failed_attempts,
                         locked_until, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
                    """,
                    (
                        username,
                        password_hash,
                        role,
                        1 if review_only else 0,
                        1 if can_edit else 0,
                        totp_secret,
                        int(last_totp_step),
                        now,
                        now,
                    ),
                )
                user_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ValueError("用户名已存在") from exc
        self._audit(
            "user_created",
            username,
            role=role,
            review_only=review_only,
            can_edit=can_edit,
        )
        return AuthUser(
            id=user_id,
            username=username,
            role=role,
            review_only=review_only,
            can_edit=can_edit,
        )

    def set_password(self, username: str, password: str) -> None:
        validate_password(password)
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        encoded = hash_password(password)
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (encoded, _now(), row["id"]),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        self._audit("password_reset", row["username"])

    def set_disabled(self, username: str, disabled: bool) -> None:
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET disabled = ?, updated_at = ? WHERE id = ?",
                (1 if disabled else 0, _now(), row["id"]),
            )
            if disabled:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        self._audit("user_disabled" if disabled else "user_enabled", row["username"])

    def delete_user(self, username: str) -> None:
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        with self._db() as conn:
            conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
        self._audit("user_deleted", row["username"])

    def set_totp(self, username: str, secret: str, *, last_step: int = 0) -> None:
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET totp_secret = ?, last_totp_step = ?, updated_at = ? WHERE id = ?",
                (str(secret or "").strip(), max(0, int(last_step)), _now(), row["id"]),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        self._audit("totp_enabled" if secret else "totp_disabled", row["username"])

    def unlock(self, username: str) -> None:
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET failed_attempts = 0, locked_until = 0, updated_at = ? WHERE id = ?",
                (_now(), row["id"]),
            )
        self._audit("account_unlocked", row["username"])

    def revoke_sessions(self, username: str) -> int:
        username = validate_username(username)
        row = self._user_row(username)
        if row is None:
            raise ValueError("用户不存在")
        with self._db() as conn:
            cursor = conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
            count = cursor.rowcount
        self._audit("sessions_revoked", row["username"], count=count)
        return int(count or 0)

    def list_users(self) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT id, username, role, review_only, can_edit, totp_secret,
                       disabled, failed_attempts, locked_until, created_at, updated_at
                FROM users ORDER BY username
                """
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "username": row["username"],
                "role": row["role"],
                "review_only": bool(row["review_only"]),
                "can_edit": bool(row["can_edit"]),
                "totp": bool(row["totp_secret"]),
                "disabled": bool(row["disabled"]),
                "failed_attempts": int(row["failed_attempts"] or 0),
                "locked_until": _iso(row["locked_until"]),
                "created_at": _iso(row["created_at"]),
                "updated_at": _iso(row["updated_at"]),
            }
            for row in rows
        ]

    # -- 登录与会话 -------------------------------------------------------

    def _record_attempt(self, username: str, ip: str, now: float, success: bool) -> None:
        with self._db() as conn:
            conn.execute(
                "INSERT INTO login_attempts (username, ip, at, success) VALUES (?, ?, ?, ?)",
                (str(username or "")[:64], str(ip or "")[:64], now, 1 if success else 0),
            )
            # 顺手清理一天前的记录，表规模保持可控
            conn.execute("DELETE FROM login_attempts WHERE at < ?", (now - 86400,))

    def _ip_failures(self, ip: str, now: float) -> int:
        if not ip:
            return 0
        since = now - self.policy.ip_window_seconds
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM login_attempts "
                "WHERE ip = ? AND success = 0 AND at > ?",
                (str(ip)[:64], since),
            ).fetchone()
        return int(row["n"] if row else 0)

    def _verify(self, password: str, encoded: str) -> bool:
        with self._verify_slots:
            return verify_password(password, encoded)

    def _record_failure(self, row: sqlite3.Row, now: float) -> bool:
        """记录一次账号失败；返回是否刚刚触发锁定。

        使用 ``failed_attempts = failed_attempts + 1`` 原子递增，避免并发登录
        失败时相互覆盖计数。
        """
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET failed_attempts = failed_attempts + 1, updated_at = ? "
                "WHERE id = ?",
                (now, row["id"]),
            )
            current = conn.execute(
                "SELECT failed_attempts FROM users WHERE id = ?", (row["id"],)
            ).fetchone()
            attempts = int(current["failed_attempts"] if current else 0)
            locked = attempts >= self.policy.max_fails
            locked_until = now + self.policy.lock_seconds if locked else 0
            if locked:
                conn.execute(
                    "UPDATE users SET locked_until = ?, updated_at = ? WHERE id = ?",
                    (locked_until, now, row["id"]),
                )
        if locked:
            self._audit(
                "account_locked",
                row["username"],
                until=_iso(locked_until),
                attempts=attempts,
            )
        return locked

    def authenticate(
        self,
        username: str,
        password: str,
        totp_code: str = "",
        *,
        ip: str = "",
        user_agent: str = "",
    ) -> AuthResult:
        username = str(username or "").strip()
        now = _now()

        if self._ip_failures(ip, now) >= self.policy.ip_max_fails:
            self._audit("login_rate_limited", username, ip, user_agent)
            return AuthResult(
                False,
                error="rate_limited",
                retry_after=self.policy.ip_window_seconds,
            )

        row = self._user_row(username)
        if row is None:
            # 未知用户也做一次等价哈希，避免通过响应时间枚举用户名
            self._verify(password, _dummy_hash())
            self._record_attempt(username, ip, now, False)
            self._audit("login_failed", username, ip, user_agent, reason="unknown")
            return AuthResult(False, error="invalid")

        if bool(row["review_only"]):
            # 共享审核账号只允许走审核入口，避免普通登录失败把它锁定。
            self._verify(password, row["password_hash"])
            self._record_attempt(username, ip, now, False)
            self._audit(
                "login_failed",
                username,
                ip,
                user_agent,
                reason="reviewer_login_required",
            )
            return AuthResult(False, error="invalid")

        if row["disabled"]:
            self._verify(password, row["password_hash"])
            self._record_attempt(username, ip, now, False)
            self._audit("login_failed", username, ip, user_agent, reason="disabled")
            return AuthResult(False, error="invalid")

        if float(row["locked_until"] or 0) > now:
            self._verify(password, row["password_hash"])
            self._record_attempt(username, ip, now, False)
            self._audit("login_failed", username, ip, user_agent, reason="locked")
            return AuthResult(False, error="locked")

        if not self._verify(password, row["password_hash"]):
            self._record_failure(row, now)
            self._record_attempt(username, ip, now, False)
            self._audit("login_failed", username, ip, user_agent, reason="bad_password")
            return AuthResult(False, error="invalid")

        matched_step: int | None = None
        if row["totp_secret"]:
            matched_step = verify_totp(row["totp_secret"], totp_code)
            if matched_step is None or matched_step <= int(row["last_totp_step"] or 0):
                self._record_failure(row, now)
                self._record_attempt(username, ip, now, False)
                self._audit("login_failed", username, ip, user_agent, reason="totp")
                return AuthResult(False, error="invalid")

        with self._db() as conn:
            if matched_step is not None:
                conn.execute(
                    "UPDATE users SET last_totp_step = ? WHERE id = ?",
                    (matched_step, row["id"]),
                )
            conn.execute(
                "UPDATE users SET failed_attempts = 0, locked_until = 0, updated_at = ? "
                "WHERE id = ?",
                (now, row["id"]),
            )

        if needs_rehash(row["password_hash"]):
            try:
                upgraded = hash_password(password)
                with self._db() as conn:
                    conn.execute(
                        "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                        (upgraded, now, row["id"]),
                    )
            except Exception:
                logger.warning("口令哈希升级失败", exc_info=True)

        self._record_attempt(username, ip, now, True)
        self._audit("login_success", row["username"], ip, user_agent)
        return AuthResult(
            True,
            user=AuthUser(
                id=int(row["id"]),
                username=row["username"],
                role=row["role"],
                review_only=bool(row["review_only"]),
                can_edit=bool(row["can_edit"]),
            ),
        )

    # -- 共享审核账号 -----------------------------------------------------

    REVIEWER_PASSWORD_MIN_LENGTH = 6

    def ensure_reviewer_account(
        self, username: str, password: str
    ) -> AuthUser | None:
        """创建或同步共享审核账号（``review_only=1``）。

        - 用户名未被占用时创建；
        - 已存在且是审核账号时，密码变化会更新哈希并撤销旧会话；
        - 该账号始终启用、清除 TOTP，并保持 review_only=1；
        - 用户名被其他账号占用时抛出 ValueError。
        """
        username = validate_username(username)
        password = str(password or "")
        if len(password) < self.REVIEWER_PASSWORD_MIN_LENGTH:
            raise ValueError(
                f"审核共享密码至少需要 {self.REVIEWER_PASSWORD_MIN_LENGTH} 个字符"
            )
        now = _now()
        row = self._user_row(username)
        if row is None:
            with self._db() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO users
                        (username, password_hash, role, review_only, totp_secret,
                         last_totp_step, disabled, failed_attempts, locked_until,
                         created_at, updated_at)
                    VALUES (?, ?, 'user', 1, '', 0, 0, 0, 0, ?, ?)
                    """,
                    (username, hash_password(password), now, now),
                )
                user_id = int(cursor.lastrowid)
            self._audit("reviewer_account_created", username)
            return AuthUser(
                id=user_id, username=username, role="user", review_only=True
            )

        if not bool(row["review_only"]):
            raise ValueError(f"用户名 {username} 已被非审核账号占用，无法启用审核登录")

        revoke = False
        updates: list[str] = []
        params: list[object] = []
        if not verify_password(password, row["password_hash"]):
            updates.append("password_hash = ?")
            params.append(hash_password(password))
            revoke = True
        if bool(row["disabled"]):
            updates.append("disabled = 0")
        if str(row["totp_secret"] or ""):
            updates.append("totp_secret = ''")
            revoke = True
        if int(row["failed_attempts"] or 0) or float(row["locked_until"] or 0):
            updates.append("failed_attempts = 0")
            updates.append("locked_until = 0")
        if updates:
            updates.append("updated_at = ?")
            params.append(now)
            params.append(row["id"])
            with self._db() as conn:
                conn.execute(
                    f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
                    tuple(params),
                )
            if revoke:
                with self._db() as conn:
                    conn.execute(
                        "DELETE FROM sessions WHERE user_id = ?", (row["id"],)
                    )
            self._audit("reviewer_account_synced", username)
        return AuthUser(
            id=int(row["id"]), username=username, role="user", review_only=True
        )

    def authenticate_reviewer(
        self,
        password: str,
        *,
        username: str = "reviewer",
        ip: str = "",
        user_agent: str = "",
    ) -> AuthResult:
        """共享审核密码登录。

        只校验密码；失败时记录 IP 级失败，**不**累计账号锁定，避免攻击者
        故意输错把共享审核账号锁死。IP 级限速仍然生效。
        """
        username = validate_username(username)
        now = _now()

        if self._ip_failures(ip, now) >= self.policy.ip_max_fails:
            self._audit(
                "login_rate_limited", username, ip, user_agent, scope="reviewer"
            )
            return AuthResult(
                False,
                error="rate_limited",
                retry_after=self.policy.ip_window_seconds,
            )

        row = self._user_row(username)
        if row is None or not bool(row["review_only"]) or bool(row["disabled"]):
            self._verify(
                password,
                row["password_hash"] if row is not None else _dummy_hash(),
            )
            self._record_attempt(username, ip, now, False)
            self._audit(
                "login_failed",
                username,
                ip,
                user_agent,
                reason="reviewer_invalid",
                scope="reviewer",
            )
            return AuthResult(False, error="invalid")

        if float(row["locked_until"] or 0) > now:
            self._verify(password, row["password_hash"])
            self._record_attempt(username, ip, now, False)
            self._audit(
                "login_failed",
                username,
                ip,
                user_agent,
                reason="reviewer_locked",
                scope="reviewer",
            )
            return AuthResult(False, error="locked")

        if not self._verify(password, row["password_hash"]):
            self._record_attempt(username, ip, now, False)
            self._audit(
                "login_failed",
                username,
                ip,
                user_agent,
                reason="bad_password",
                scope="reviewer",
            )
            return AuthResult(False, error="invalid")

        with self._db() as conn:
            conn.execute(
                "UPDATE users SET failed_attempts = 0, locked_until = 0, updated_at = ? "
                "WHERE id = ?",
                (now, row["id"]),
            )
        self._record_attempt(username, ip, now, True)
        self._audit(
            "login_success", username, ip, user_agent, scope="reviewer"
        )
        return AuthResult(
            True,
            user=AuthUser(
                id=int(row["id"]),
                username=row["username"],
                role="user",
                review_only=True,
            ),
        )

    def create_session(
        self,
        user: AuthUser,
        *,
        ip: str = "",
        user_agent: str = "",
    ) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        csrf_token = secrets.token_urlsafe(32)
        now = _now()
        expires_at = now + self.policy.session_hours * 3600
        with self._db() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                """
                INSERT INTO sessions
                    (token_hash, user_id, csrf_token, created_at, last_seen,
                     expires_at, ip, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    user.id,
                    csrf_token,
                    now,
                    now,
                    expires_at,
                    str(ip or "")[:64],
                    str(user_agent or "")[:200],
                ),
            )
            rows = conn.execute(
                "SELECT id FROM sessions WHERE user_id = ? ORDER BY created_at DESC",
                (user.id,),
            ).fetchall()
            stale = [int(row["id"]) for row in rows[self.policy.max_sessions :]]
            if stale:
                conn.executemany(
                    "DELETE FROM sessions WHERE id = ?",
                    [(session_id,) for session_id in stale],
                )
        return token

    def get_session(self, token: str | None, *, touch: bool = True) -> AuthSession | None:
        if not token:
            return None
        token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        now = _now()
        with self._db() as conn:
            row = conn.execute(
                """
                SELECT s.*, u.username, u.role, u.review_only, u.can_edit, u.disabled
                FROM sessions s JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            expired = (
                bool(row["disabled"])
                or now >= float(row["expires_at"])
                or now - float(row["last_seen"]) > self.policy.idle_minutes * 60
            )
            if expired:
                conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
                return None
            if touch and now - float(row["last_seen"]) >= 30:
                conn.execute(
                    "UPDATE sessions SET last_seen = ? WHERE id = ?",
                    (now, row["id"]),
                )
        return AuthSession(
            user=AuthUser(
                id=int(row["user_id"]),
                username=row["username"],
                role=row["role"],
                review_only=bool(row["review_only"]),
                can_edit=bool(row["can_edit"]),
            ),
            csrf_token=row["csrf_token"],
            created_at=float(row["created_at"]),
            last_seen=now,
            expires_at=float(row["expires_at"]),
        )

    def revoke_session(self, token: str | None) -> bool:
        if not token:
            return False
        token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        with self._db() as conn:
            cursor = conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return bool(cursor.rowcount)

    def purge(self) -> None:
        now = _now()
        with self._db() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute("DELETE FROM login_attempts WHERE at < ?", (now - 86400,))

    # -- 首次启动引导 -----------------------------------------------------

    def ensure_bootstrap(self) -> str | None:
        """仅在没有任何用户时，从环境变量/密码文件创建初始管理员。"""
        if self.count_users() > 0:
            return None
        username = os.getenv("CHECK_MENTOR_BOOTSTRAP_USER", "").strip()
        password = os.getenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD", "")
        password_file = os.getenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD_FILE", "").strip()
        if password_file:
            try:
                password = Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                logger.error("无法读取引导密码文件 %s: %s", password_file, exc)
                return None
        if not username or not password:
            return None
        try:
            self.create_user(username, password, role="admin")
        except ValueError as exc:
            logger.error("引导管理员创建失败: %s", exc)
            return None
        self._audit("bootstrap_admin", username)
        logger.warning("已创建引导管理员 %s，请尽快登录并确认/轮换口令", username)
        return username


# ---------------------------------------------------------------------------
# 命令行用户管理
# ---------------------------------------------------------------------------


def _default_workspace() -> Path:
    raw = os.getenv("CHECK_MENTOR_WORKSPACE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent


def _store_from_args(args: argparse.Namespace) -> AuthStore:
    if getattr(args, "db", None):
        db_path = Path(args.db).expanduser()
    else:
        workspace = Path(args.workspace).expanduser() if args.workspace else _default_workspace()
        db_path = workspace / "runtime" / "auth" / "auth.db"
    return AuthStore(db_path)


def _read_password(args: argparse.Namespace, *, confirm: bool = True) -> str:
    if getattr(args, "password_stdin", False):
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            raise ValueError("stdin 未提供密码")
        return password
    password = getpass("新密码: ")
    if confirm:
        again = getpass("确认密码: ")
        if password != again:
            raise ValueError("两次输入的密码不一致")
    return password


def _cmd_add_user(store: AuthStore, args: argparse.Namespace) -> int:
    password = _read_password(args)
    user = store.create_user(
        args.username,
        password,
        role="admin" if args.admin else "user",
        can_edit=bool(getattr(args, "editor", False)),
    )
    role = "admin" if user.role == "admin" else ("editor" if user.can_edit else "user")
    print(f"已创建用户 {user.username}（角色：{role}）")
    return 0


def _cmd_set_password(store: AuthStore, args: argparse.Namespace) -> int:
    password = _read_password(args)
    store.set_password(args.username, password)
    print(f"已更新 {args.username} 的密码，并撤销其全部会话")
    return 0


def _cmd_list_users(store: AuthStore, _: argparse.Namespace) -> int:
    users = store.list_users()
    if not users:
        print("（还没有用户）")
        return 0
    print(f"{'用户名':<24} {'角色':<8} {'TOTP':<5} {'状态':<8} {'失败':<5} {'锁定至'}")
    for user in users:
        status = "禁用" if user["disabled"] else "正常"
        role = (
            "reviewer"
            if user.get("review_only")
            else ("editor" if user.get("can_edit") else user["role"])
        )
        print(
            f"{user['username']:<24} {role:<8} "
            f"{'是' if user['totp'] else '否':<5} {status:<8} "
            f"{user['failed_attempts']:<5} {user['locked_until'] or '-'}"
        )
    return 0


def _cmd_set_disabled(store: AuthStore, args: argparse.Namespace, disabled: bool) -> int:
    store.set_disabled(args.username, disabled)
    print(f"已{'禁用' if disabled else '启用'}用户 {args.username}")
    return 0


def _cmd_enable_totp(store: AuthStore, args: argparse.Namespace) -> int:
    if not store.user_exists(args.username):
        raise ValueError("用户不存在")
    secret = generate_totp_secret()
    uri = otpauth_uri(args.username, secret)
    print("请立即在身份验证器（Google Authenticator / 1Password / Aegis 等）中添加：")
    print(f"  Secret: {secret}")
    print(f"  URI:    {uri}")
    print("Secret 只显示这一次，请勿截图外传；完成后清理终端回滚缓冲。")
    code = input("输入验证器当前 6 位验证码以确认启用: ").strip()
    step = verify_totp(secret, code)
    if step is None:
        print("验证码不正确，未启用 TOTP。", file=sys.stderr)
        return 2
    store.set_totp(args.username, secret, last_step=step)
    print(f"已为 {args.username} 启用 TOTP，并撤销其全部会话")
    return 0


def _cmd_disable_totp(store: AuthStore, args: argparse.Namespace) -> int:
    store.set_totp(args.username, "")
    print(f"已为 {args.username} 关闭 TOTP，并撤销其全部会话")
    return 0


def _cmd_delete_user(store: AuthStore, args: argparse.Namespace) -> int:
    if not args.yes:
        confirm = input(f"输入用户名 {args.username} 以确认删除: ").strip()
        if confirm != args.username:
            print("已取消。", file=sys.stderr)
            return 2
    store.delete_user(args.username)
    print(f"已删除用户 {args.username}")
    return 0


def _cmd_unlock(store: AuthStore, args: argparse.Namespace) -> int:
    store.unlock(args.username)
    print(f"已解锁用户 {args.username}")
    return 0


def _cmd_revoke_sessions(store: AuthStore, args: argparse.Namespace) -> int:
    count = store.revoke_sessions(args.username)
    print(f"已撤销 {count} 个会话")
    return 0


def _cmd_tail_audit(store: AuthStore, args: argparse.Namespace) -> int:
    try:
        lines = store.audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        print("（还没有审计日志）")
        return 0
    for line in lines[-max(1, args.lines) :]:
        print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.auth",
        description="Check-Mentor 登录账号管理（不会创建 Web 注册入口）",
    )
    parser.add_argument("--workspace", default=None, help="工作区根目录（默认 $CHECK_MENTOR_WORKSPACE 或仓库根目录）")
    parser.add_argument("--db", default=None, help="直接指定 auth.db 路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser("add-user", help="创建用户")
    add.add_argument("username")
    add.add_argument("--admin", action="store_true", help="授予管理员角色")
    add.add_argument(
        "--editor",
        action="store_true",
        help="授予审核编辑权限（可修改报告、使用 AI 协同编辑和版本回退）",
    )
    add.add_argument("--password-stdin", action="store_true", help="从 stdin 读取密码（自动化用）")
    add.set_defaults(func=_cmd_add_user)

    reset = sub.add_parser("set-password", help="重置密码并撤销该用户全部会话")
    reset.add_argument("username")
    reset.add_argument("--password-stdin", action="store_true")
    reset.set_defaults(func=_cmd_set_password)

    listing = sub.add_parser("list-users", help="列出用户")
    listing.set_defaults(func=_cmd_list_users)

    disable = sub.add_parser("disable", help="禁用用户并撤销会话")
    disable.add_argument("username")
    disable.set_defaults(func=lambda s, a: _cmd_set_disabled(s, a, True))

    enable = sub.add_parser("enable", help="重新启用用户")
    enable.add_argument("username")
    enable.set_defaults(func=lambda s, a: _cmd_set_disabled(s, a, False))

    delete = sub.add_parser("delete", help="删除用户")
    delete.add_argument("username")
    delete.add_argument("--yes", action="store_true", help="跳过确认")
    delete.set_defaults(func=_cmd_delete_user)

    unlock = sub.add_parser("unlock", help="解除账号锁定并清零失败次数")
    unlock.add_argument("username")
    unlock.set_defaults(func=_cmd_unlock)

    revoke = sub.add_parser("revoke-sessions", help="撤销用户全部会话")
    revoke.add_argument("username")
    revoke.set_defaults(func=_cmd_revoke_sessions)

    totp_on = sub.add_parser("enable-totp", help="生成并启用 TOTP 双因素")
    totp_on.add_argument("username")
    totp_on.set_defaults(func=_cmd_enable_totp)

    totp_off = sub.add_parser("disable-totp", help="关闭 TOTP 双因素")
    totp_off.add_argument("username")
    totp_off.set_defaults(func=_cmd_disable_totp)

    audit = sub.add_parser("tail-audit", help="查看最近审计日志")
    audit.add_argument("--lines", type=int, default=50)
    audit.set_defaults(func=_cmd_tail_audit)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        store = _store_from_args(args)
    except Exception as exc:
        print(f"无法初始化认证数据库: {exc}", file=sys.stderr)
        return 1
    try:
        return int(args.func(store, args))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
