"""可部署的 Web 服务：上传教师提交包，异步生成官方报告、非官方主页与 Dashboard。

首页是导师主页画廊；主页由独立的 AI 流程基于原始材料生成，与官方报告
分开排队、分别缓存、互不读取对方的分析结论。

启动方式::

    uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1

设计要点：

- 报告生成是长任务，放入单线程 ``ThreadPoolExecutor`` 排队执行；
- 支持批量上传：每个文件作为一份独立提交分别入队，``/api/queue`` 与首页
  队列面板会明确显示运行中任务、排队位置与最近完成情况；
- 任务状态持久化到 ``<workspace>/runtime/jobs/*.json``，重启后仍可查询；
- 默认使用 ``CHECK_MENTOR_AUTH_MODE=session``：全部页面与 API 需要登录，
  账号由 ``python -m core.auth`` 创建，支持 TOTP、锁定、会话过期与审计；
- ``CHECK_MENTOR_AUTH_MODE=token`` 保留旧的静态 Bearer Token 模式，
  仅建议用于机器对机器调用；``off`` 仅供本地开发；
- 审核页把教师原始提交快照与报告并排展示，支持复用已入库数据重新生成；
  审核员可提交报告修改建议，管理员在审核页或首页待审核列表中通过并应用，
  应用前自动备份报告；
- 审核员与管理员可查看教师的全部入库文件、历史任务记录，以及在
  ``CHECK_MENTOR_KEEP_UPLOADS=1`` 时保留的原始上传文件；
- 教师画像带“是否通过”标记，显示在首页教师列表中，仅管理员可修改；
- 所有上传文件都会做文件名清洗和总大小限制，防止路径穿越与磁盘占满；
- 响应统一附加 CSP、HSTS（HTTPS 时）、X-Frame-Options 等安全头。
"""
from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.concurrency import run_in_threadpool

from .auth import (
    LOGIN_CSRF_COOKIE,
    SESSION_COOKIE,
    AuthPolicy,
    AuthStore,
)
from .ai_usage import AIUsageStore, month_start_epoch
from .auto_report import regenerate_report, run_pdf_report
from .dashboard import build_dashboard
from .homepage import (
    HOMEPAGE_CONTENT_FILENAME,
    HOMEPAGE_SUFFIX,
    SCHEMA_VERSION as HOMEPAGE_SCHEMA_VERSION,
    build_homepage,
    list_homepage_teachers,
)
from .report_versions import ReportVersionStore
from .review import SNAPSHOT_FILENAME, build_review, load_submission
from .review_changes import ReviewChangeError, ReviewChangeStore
from .review_comments import ReviewCommentStore
from .report_writer import teacher_display_name
from .teacher_skill import build_skill_context, build_teacher_skill
from .title_repair import is_weak_title, normalize_title_text
from .teacher_delete import delete_teacher_profile
from .teacher_departments import (
    load_teacher_departments,
    resolve_teacher_department,
)
from .teacher_status import TeacherStatusStore
from .time_display import CHINA_TZ, format_china_time

logger = logging.getLogger("check_mentor.web")

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT_SUFFIX = "_final_report.md"
DASHBOARD_SUFFIX = "_dashboard.html"
_JOB_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
_BAD_TEACHER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_BAD_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "")
    if not raw:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _request_is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


def _cookie_secure(request: Request) -> bool:
    """Secure 属性：显式配置优先；否则仅在 HTTPS 请求上设置。"""
    raw = os.getenv("CHECK_MENTOR_SECURE_COOKIES", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    return _request_is_https(request)


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "unknown"


async def _json_or_form(request: Request) -> dict[str, Any]:
    """读取 JSON 或表单请求体，统一返回 dict。"""
    content_type = (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
    )
    if content_type == "application/json":
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="请求格式错误") from exc
    else:
        form = await request.form()
        payload = dict(form)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求格式错误")
    return payload


def _safe_next(value: str | None) -> str:
    """只允许站内相对路径，防止登录后的开放重定向。"""
    target = str(value or "").strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    if any(ch in target for ch in "\r\n\x00"):
        return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return "/"
    return target


def _origin_ok(request: Request) -> bool:
    """对跨站写操作做 Origin 校验（缺少 Origin 的 API 客户端仍受 CSRF 保护）。"""
    origin = request.headers.get("origin", "").strip()
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = request.headers.get("host", "").strip()
    return bool(host) and parsed.netloc.lower() == host.lower()


def _sec_fetch_ok(request: Request) -> bool:
    value = request.headers.get("sec-fetch-site", "").strip().lower()
    return not value or value in ("same-origin", "none")


def _supplied_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
    supplied = supplied or request.headers.get("x-api-token", "").strip()
    supplied = supplied or request.query_params.get("token", "").strip()
    return supplied


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PUBLIC_PATHS = frozenset({
    "/healthz", "/login", "/favicon.ico", "/favicon.svg",
    "/apple-touch-icon.png", "/site.webmanifest",
})
_PUBLIC_ASSETS = frozenset({
    "logo.svg", "logo-mark.svg", "logo-banner.svg", "logo-banner.png",
    "logo-16.png", "logo-32.png", "logo-48.png", "logo-192.png",
    "logo-512.png", "favicon.svg", "favicon.ico",
    "apple-touch-icon.png", "site.webmanifest", "social-preview.png",
})
_ASSETS_DIR = REPO_ROOT / "assets"


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/assets/")


def _set_cookie(
    response: Response,
    key: str,
    value: str,
    request: Request,
    *,
    max_age: int,
) -> None:
    response.set_cookie(
        key,
        value,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
    )


def _clear_cookie(response: Response, key: str, request: Request) -> None:
    response.delete_cookie(
        key,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
    )


def _apply_security_headers(
    response: Response, request: Request, nonce: str
) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    # 同源发送完整来源，跨站不发送。不能用 no-referrer：Chromium 在内核实现中
    # 会把 no-referrer 页面的同源表单 POST 的 Origin 序列化为 null，导致 CSRF
    # 的 Origin 校验把合法登录拦下（详见 login_submit）。
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault(
        "Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; base-uri 'none'; object-src 'none'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'",
    )
    if _request_is_https(request):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    content_type = response.headers.get("content-type", "")
    if content_type.startswith(("text/html", "application/json")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# ---------------------------------------------------------------------------
# 安全工具
# ---------------------------------------------------------------------------


def safe_teacher(value: str) -> str:
    """校验教师名，阻止路径穿越与文件系统保留字符。"""
    teacher = (value or "").strip()
    if not teacher or len(teacher) > 80 or teacher in (".", ".."):
        raise HTTPException(status_code=400, detail="教师姓名不合法")
    if _BAD_TEACHER_CHARS.search(teacher) or ".." in teacher:
        raise HTTPException(status_code=400, detail="教师姓名包含非法字符")
    return teacher


def _teacher_or_404(value: str) -> str:
    try:
        return safe_teacher(value)
    except HTTPException:
        raise HTTPException(status_code=404, detail="未找到该教师")


_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_filename(value: str | None, index: int = 0) -> str:
    name = Path(value or "").name
    name = _BAD_FILENAME_CHARS.sub("_", name).strip(" .")
    if not name:
        name = f"upload-{index}.bin"
    stem, suffix = Path(name).stem[:100], Path(name).suffix[:20]
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"file_{stem}"
    return f"{stem}{suffix}"


def _artifact_path(root: Path, teacher: str, filename: str) -> Path:
    target = (root / "output" / filename).resolve()
    output_root = (root / "output").resolve()
    if output_root not in target.parents and target != output_root:
        raise HTTPException(status_code=404, detail="未找到产物")
    return target


def _review_teacher_or_404(settings: Settings, value: str) -> str:
    """审核相关接口：教师必须已有分析数据或报告。"""
    teacher = _teacher_or_404(value)
    root = settings.workspace
    has_data = (root / "data" / teacher).is_dir()
    has_report = _artifact_path(root, teacher, f"{teacher}{REPORT_SUFFIX}").is_file()
    if not (has_data or has_report):
        raise HTTPException(status_code=404, detail="未找到该教师的分析数据")
    return teacher


# ---------------------------------------------------------------------------
# 任务存储
# ---------------------------------------------------------------------------


class JobStore:
    """以 JSON 文件持久化任务状态；服务重启后仍能查询历史任务。"""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _path(self, job_id: str) -> Path:
        if not _JOB_ID_RE.fullmatch(job_id or ""):
            raise HTTPException(status_code=404, detail="任务不存在")
        return self.directory / f"{job_id}.json"

    def _read(self, job_id: str) -> dict[str, Any] | None:
        path = self._path(job_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _write(self, job_id: str, data: dict[str, Any]) -> None:
        path = self._path(job_id)
        tmp = path.with_name(f"{job_id}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def save(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._write(job["id"], job)
        return job

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read(job_id)

    def update(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            job = self._read(job_id)
            if job is None:
                return None
            job.update(fields)
            job["updated_at"] = _now()
            self._write(job_id, job)
            return job

    def delete(self, job_id: str) -> bool:
        """删除任务记录；返回是否确有文件被删除。"""
        with self._lock:
            path = self._path(job_id)
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

    def list(self, limit: int | None = 20) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        with self._lock:
            for path in self.directory.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("id"):
                        jobs.append(data)
                except Exception:
                    continue
        jobs.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        if limit is None:
            return jobs
        return jobs[: max(0, int(limit))]


# ---------------------------------------------------------------------------
# 应用设置
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    workspace: Path
    uploads: Path
    jobs: JobStore
    executor: ThreadPoolExecutor
    max_upload_bytes: int
    max_batch_bytes: int
    max_batch_files: int
    workers: int
    keep_uploads: bool
    auth: AuthStore
    auth_mode: str
    allow_api_token: bool
    reviews: ReviewCommentStore
    changes: ReviewChangeStore
    versions: ReportVersionStore
    teacher_status: TeacherStatusStore
    ai_usage: AIUsageStore
    ai_edit_monthly_quota: int = 100
    reviewer_enabled: bool = False
    reviewer_username: str = "reviewer"


def _settings(request: Request) -> Settings:
    return request.app.state.settings


# ---------------------------------------------------------------------------
# 访问控制
# ---------------------------------------------------------------------------


def _unauthorized(request: Request) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"detail": "需要登录"},
            status_code=401,
            headers={"WWW-Authenticate": "Session"},
        )
    target = f"/login?next={quote(request.url.path, safe='/')}"
    return RedirectResponse(target, status_code=303)


def _forbidden(detail: str = "请求被拒绝") -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=403)


def _gate_token(request: Request) -> Response | None:
    """旧的静态 Token 模式：失败关闭（未配置 Token 时拒绝全部受保护路由）。"""
    if _is_public_path(request.url.path):
        return None
    expected = os.getenv("CHECK_MENTOR_API_TOKEN", "").strip()
    if not expected:
        return JSONResponse(
            {"detail": "服务端未配置访问令牌（CHECK_MENTOR_API_TOKEN）"},
            status_code=503,
        )
    supplied = _supplied_token(request)
    if not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    ):
        return JSONResponse(
            {"detail": "需要有效的访问令牌"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.auth_via = "token"
    return None


def _gate_session(settings: Settings, request: Request) -> Response | None:
    path = request.url.path
    if _is_public_path(path):
        return None

    # 可选的机器调用：仅 /api/*，且必须显式开启 CHECK_MENTOR_ALLOW_API_TOKEN
    if path.startswith("/api/") and settings.allow_api_token:
        expected = os.getenv("CHECK_MENTOR_API_TOKEN", "").strip()
        supplied = _supplied_token(request)
        if expected and supplied and hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            request.state.auth_via = "api_token"
            return None

    cookie = request.cookies.get(SESSION_COOKIE)
    session = settings.auth.get_session(cookie)
    if session is None:
        response = _unauthorized(request)
        if cookie:
            _clear_cookie(response, SESSION_COOKIE, request)
        return response

    request.state.user = session.user
    request.state.session = session
    request.state.auth_via = "session"

    if request.method not in _SAFE_METHODS:
        if not _origin_ok(request) or not _sec_fetch_ok(request):
            return _forbidden("跨站请求被拒绝")
        # 登出表单由路由读取表单字段校验，其余写操作要求请求头中的 CSRF Token
        if path != "/logout":
            supplied = request.headers.get("x-csrf-token", "").strip()
            if not supplied or not hmac.compare_digest(
                supplied.encode("utf-8"), session.csrf_token.encode("utf-8")
            ):
                return _forbidden("CSRF 校验失败，请刷新页面后重试")
    return None


def _gate(settings: Settings, request: Request) -> Response | None:
    path = request.url.path
    if (
        _env_bool("CHECK_MENTOR_REQUIRE_HTTPS", False)
        and path != "/healthz"
        and not _request_is_https(request)
    ):
        return RedirectResponse(
            str(request.url.replace(scheme="https")), status_code=308
        )
    if settings.auth_mode == "token":
        return _gate_token(request)
    if settings.auth_mode == "session":
        return _gate_session(settings, request)
    return None


def _is_reviewer(user: Any) -> bool:
    return bool(user is not None and getattr(user, "review_only", False))


# 共享审核账号只能访问首页、审核列表、报告、主页、Dashboard、对比页与审核接口。
_REVIEWER_GET_EXACT = {"/", "/review", "/api/teachers"}
_REVIEWER_GET_PREFIXES = (
    "/review/",
    "/report/",
    "/dashboard/",
    "/home/",
    "/api/reviews/",
)
_REVIEWER_POST_EXACT = {"/logout"}
_REVIEWER_POST_PREFIXES = ("/api/reviews/",)


def _reviewer_allowed(method: str, path: str) -> bool:
    method = method.upper()
    if method in ("GET", "HEAD"):
        return path in _REVIEWER_GET_EXACT or path.startswith(_REVIEWER_GET_PREFIXES)
    if method == "POST":
        return path in _REVIEWER_POST_EXACT or path.startswith(_REVIEWER_POST_PREFIXES)
    return False


# 审核编辑：可浏览与编辑报告，但不能上传、生成或管理账号。
_EDITOR_GET_EXACT = {"/", "/review", "/api/teachers"}
_EDITOR_GET_PREFIXES = (
    "/review/",
    "/report/",
    "/home/",
    "/dashboard/",
    "/api/reviews/",
    "/api/reports/",
    "/api/teachers/",
)
_EDITOR_POST_EXACT = {"/logout"}
_EDITOR_POST_PREFIXES = ("/api/reviews/", "/api/reports/")


def _editor_allowed(method: str, path: str) -> bool:
    method = method.upper()
    if method in ("GET", "HEAD"):
        return path in _EDITOR_GET_EXACT or path.startswith(_EDITOR_GET_PREFIXES)
    if method == "POST":
        return path in _EDITOR_POST_EXACT or path.startswith(_EDITOR_POST_PREFIXES)
    return False


def _editor_forbidden(request: Request) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"detail": "审核编辑账号无权执行该操作"}, status_code=403
        )
    return HTMLResponse(
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>403 · 无权限</title></head>"
        "<body style='font-family:sans-serif;padding:40px;line-height:1.7'>"
        "<h1>403 · 无权限</h1>"
        "<p>审核编辑账号可以查看和修改报告、使用 AI 协同编辑与版本历史；"
        "上传生成和账号管理仅限管理员。</p>"
        "<p><a href='/'>返回首页</a></p></body></html>",
        status_code=403,
    )


def _reviewer_forbidden(request: Request) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"detail": "审核账号无权执行该操作"}, status_code=403
        )
    return HTMLResponse(
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>403 · 无权限</title></head>"
        "<body style='font-family:sans-serif;padding:40px;line-height:1.7'>"
        "<h1>403 · 无权限</h1>"
        "<p>审核账号只能查看报告、个人主页、数据看板与提交对比，并提交审核意见或修改建议。</p>"
        "<p><a href='/'>返回首页</a></p></body></html>",
        status_code=403,
    )


def _role_label(user: Any) -> str:
    if _is_reviewer(user):
        return "只读审核员"
    if bool(getattr(user, "can_edit", False)):
        return "审核编辑"
    role = str(getattr(user, "role", "") or "")
    return {"admin": "管理员", "user": "用户"}.get(role, role)


def _is_editor(user: Any) -> bool:
    """可编辑报告的审核用户（不含只读审核员与管理员）。"""
    return bool(
        user is not None
        and getattr(user, "can_edit", False)
        and not _is_reviewer(user)
        and getattr(user, "role", "") != "admin"
    )


def _can_edit_reports(request: Request, settings: Settings) -> bool:
    user = getattr(request.state, "user", None)
    return _is_admin(request, settings) or _is_editor(user)


def _require_report_editor(request: Request) -> None:
    if not _can_edit_reports(request, _settings(request)):
        raise HTTPException(status_code=403, detail="需要审核编辑权限")


def _is_admin(request: Request, settings: Settings) -> bool:
    """会话模式下仅管理员可应用/拒绝修改建议；token/off 模式视作管理员。"""
    if settings.auth_mode != "session":
        return True
    user = getattr(request.state, "user", None)
    return bool(
        user is not None
        and getattr(user, "role", "") == "admin"
        and not _is_reviewer(user)
    )


def _require_admin(
    request: Request, detail: str = "仅管理员可以审核并应用修改"
) -> None:
    if not _is_admin(request, _settings(request)):
        raise HTTPException(status_code=403, detail=detail)


def _is_staff(request: Request, settings: Settings) -> bool:
    """审核员、审核编辑与管理员可以查看提交文件、上传记录。"""
    user = getattr(request.state, "user", None)
    return (
        _is_reviewer(user)
        or _is_editor(user)
        or _is_admin(request, settings)
    )


def _require_staff(request: Request) -> None:
    if not _is_staff(request, _settings(request)):
        raise HTTPException(
            status_code=403, detail="仅审核人员和管理员可以查看上传文件与记录"
        )


# ---------------------------------------------------------------------------
# 教师与产物
# ---------------------------------------------------------------------------


def _load_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_metadata(root: Path, teacher: str) -> dict[str, Any]:
    path = root / "data" / teacher / "metadata_items.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _paper_count(root: Path, teacher: str) -> int:
    metadata = _read_metadata(root, teacher)
    if metadata:
        return len(metadata)
    main_dir = root / "data" / teacher / "main"
    try:
        return len(list(main_dir.glob("*.md")))
    except Exception:
        return 0


_WEAK_RESEARCH_AREAS = {
    "研究工作", "研究", "科研工作", "研究方向", "学术研究", "主要研究",
    "其他", "暂无", "未分类",
    "research", "research work", "research direction", "research directions",
    "general", "other", "n/a", "none",
}


def _clean_research_areas(values: Any, limit: int = 4) -> list[str]:
    """去掉“研究工作”这类占位标签，避免卡片上出现空泛的方向。"""
    areas: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if not text or len(text) < 2:
            continue
        key = text.lower()
        if key in seen or key in _WEAK_RESEARCH_AREAS:
            continue
        seen.add(key)
        areas.append(text)
        if len(areas) >= limit:
            break
    return areas


def list_teachers(root: Path) -> list[dict[str, Any]]:
    names: set[str] = set()
    data_dir = root / "data"
    if data_dir.is_dir():
        for child in data_dir.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            # 只把真正的教师工作目录列出来，忽略 data/cited 之类的散落目录
            if any(
                (child / marker).exists()
                for marker in (
                    "metadata_items.json",
                    "teacher_requirements.md",
                    "ingestion_manifest.json",
                    "main",
                )
            ):
                names.add(child.name)
    output_dir = root / "output"
    if output_dir.is_dir():
        for path in output_dir.iterdir():
            if not path.is_file():
                continue
            if path.name.endswith(REPORT_SUFFIX):
                names.add(path.name[: -len(REPORT_SUFFIX)])
            elif path.name.endswith(DASHBOARD_SUFFIX):
                names.add(path.name[: -len(DASHBOARD_SUFFIX)])

    departments = load_teacher_departments(REPO_ROOT)
    departments.update(load_teacher_departments(root))
    teachers: list[dict[str, Any]] = []
    for name in names:
        if _BAD_TEACHER_CHARS.search(name) or ".." in name:
            continue
        report = output_dir / f"{name}{REPORT_SUFFIX}"
        dashboard = output_dir / f"{name}{DASHBOARD_SUFFIX}"
        homepage = output_dir / f"{name}{HOMEPAGE_SUFFIX}"
        data_root = data_dir / name
        homepage_content = _load_json_file(data_root / HOMEPAGE_CONTENT_FILENAME)
        snapshot = _load_json_file(data_root / "submission_snapshot.json")
        catalog = _load_json_file(data_root / "publication_catalog.json")
        catalog_author = (
            catalog.get("author") if isinstance(catalog.get("author"), dict) else {}
        )
        content = (
            homepage_content.get("content")
            if isinstance(homepage_content.get("content"), dict)
            else {}
        )
        areas = _clean_research_areas(
            [
                item.get("name")
                for item in content.get("research_areas") or []
                if isinstance(item, dict)
            ]
        )
        if not areas:
            bohrium = _load_json_file(data_root / "bohrium_profile.json")
            areas = _clean_research_areas(
                bohrium.get("research_directions") or []
            )
        stamps = [
            path.stat().st_mtime
            for path in (
                report,
                dashboard,
                homepage,
                data_root / "metadata_items.json",
                data_root / "teacher_requirements.md",
            )
            if path.exists()
        ]
        updated = (
            datetime.fromtimestamp(max(stamps), timezone.utc).isoformat()
            if stamps
            else None
        )
        raw_affiliation = str(
            content.get("affiliation")
            or homepage_content.get("affiliation")
            or ""
        ).strip()
        department = resolve_teacher_department(
            name,
            institute=str(snapshot.get("institute") or ""),
            affiliation=raw_affiliation,
            catalog_institutions=catalog_author.get("institutions") or [],
            departments=departments,
        )
        affiliation = department or raw_affiliation
        teachers.append(
            {
                "name": name,
                "display_name": teacher_display_name(name, "Chinese"),
                "papers": _paper_count(root, name),
                "has_report": report.is_file(),
                "has_homepage": homepage.is_file(),
                "has_dashboard": dashboard.is_file(),
                "has_snapshot": (data_root / SNAPSHOT_FILENAME).is_file(),
                "updated_at": updated,
                "homepage_url": f"/home/{quote(name)}",
                "dashboard_url": f"/dashboard/{quote(name)}",
                "report_url": f"/report/{quote(name)}",
                "download_url": f"/report/{quote(name)}/download",
                "review_url": f"/review/{quote(name)}",
                "tagline": str(content.get("tagline") or ""),
                "affiliation": affiliation,
                "department": department,
                "research_areas": areas[:4],
                "homepage_source": str(homepage_content.get("source") or ""),
                "homepage_generated_at": str(
                    homepage_content.get("generated_at") or ""
                ),
            }
        )
    teachers.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return teachers


def _job_order(job: dict[str, Any]) -> tuple[str, str]:
    return (str(job.get("created_at") or ""), str(job.get("id") or ""))


def _queue_positions(jobs: list[dict[str, Any]]) -> tuple[dict[str, int], int]:
    """按提交顺序计算排队位置；仅 ``queued`` 任务进入队列。"""
    queued = sorted(
        (job for job in jobs if job.get("status") == "queued"), key=_job_order
    )
    positions = {str(job["id"]): index + 1 for index, job in enumerate(queued)}
    return positions, len(queued)


def _public_job(
    job: dict[str, Any],
    *,
    queue_positions: dict[str, int] | None = None,
    queue_total: int = 0,
) -> dict[str, Any]:
    teacher = job.get("teacher") or ""
    status = job.get("status")
    public = {
        "id": job.get("id"),
        "kind": job.get("kind", "analyze"),
        "status": status,
        "teacher": teacher,
        "filename": job.get("filename"),
        "batch_id": job.get("batch_id"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
        "queue_total": queue_total,
        "queue_position": (
            (queue_positions or {}).get(str(job.get("id")))
            if status == "queued"
            else None
        ),
    }
    if status == "success" and teacher:
        public["counts"] = job.get("counts")
        public["report_url"] = f"/report/{quote(teacher)}"
        public["homepage_url"] = f"/home/{quote(teacher)}"
        public["dashboard_url"] = f"/dashboard/{quote(teacher)}"
        public["download_url"] = f"/report/{quote(teacher)}/download"
        public["review_url"] = f"/review/{quote(teacher)}"
    return public


def _queue_snapshot(settings: Settings, recent_limit: int = 20) -> dict[str, Any]:
    """返回处理队列快照：运行中、按位置排序的排队任务与最近完成。"""
    jobs = settings.jobs.list(None)
    positions, queue_total = _queue_positions(jobs)
    running = [job for job in jobs if job.get("status") == "running"]
    running.sort(key=_job_order)
    queued = sorted(
        (job for job in jobs if job.get("status") == "queued"), key=_job_order
    )
    recent = [
        job for job in jobs if job.get("status") in ("success", "failed")
    ][:recent_limit]
    counts = {"queued": queue_total, "running": len(running), "success": 0, "failed": 0}
    for job in jobs:
        status = job.get("status")
        if status in ("success", "failed"):
            counts[status] += 1
    return {
        "workers": settings.workers,
        "counts": counts,
        "queue_total": queue_total,
        "running": [
            _public_job(job, queue_positions=positions, queue_total=queue_total)
            for job in running
        ],
        "queued": [
            _public_job(job, queue_positions=positions, queue_total=queue_total)
            for job in queued
        ],
        "recent": [
            _public_job(job, queue_positions=positions, queue_total=queue_total)
            for job in recent
        ],
    }


# ---------------------------------------------------------------------------
# 教师提交文件与上传记录（审核员 / 管理员）
# ---------------------------------------------------------------------------

# 文本类文件只以 text/plain 返回，避免用户上传的 HTML/SVG 在本站执行。
_TEXT_FILE_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".json",
        ".jsonl",
        ".csv",
        ".tsv",
        ".log",
        ".yaml",
        ".yml",
        ".xml",
        ".tex",
        ".bib",
    }
)
_IMAGE_FILE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_FILE_LIST_LIMIT = 500


def _human_size(size: int) -> str:
    size = max(0, int(size or 0))
    if size < 1024:
        return f"{size} B"
    if size < 1024**2:
        return f"{size / 1024:.1f} KB"
    if size < 1024**3:
        return f"{size / 1024**2:.1f} MB"
    return f"{size / 1024**3:.1f} GB"


def _file_entry(path: Path, base: Path) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    try:
        relative = path.relative_to(base).as_posix()
    except ValueError:
        return None
    return {
        "path": relative,
        "name": path.name,
        "size": int(stat.st_size),
        "size_label": _human_size(stat.st_size),
        "modified_at": datetime.fromtimestamp(
            stat.st_mtime, timezone.utc
        ).isoformat(timespec="seconds"),
        "suffix": path.suffix.lower(),
    }


def _list_files(base: Path, limit: int = _FILE_LIST_LIMIT) -> list[dict[str, Any]]:
    """递归列出目录内的普通文件（不跟随符号链接，忽略隐藏文件）。"""
    base = Path(base)
    if not base.is_dir():
        return []
    base = base.resolve()
    entries: list[dict[str, Any]] = []
    for current, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = Path(current) / name
            if path.is_symlink():
                continue
            entry = _file_entry(path, base)
            if entry is not None:
                entries.append(entry)
            if len(entries) >= max(1, int(limit)):
                return entries
    return entries


def _teacher_files_payload(settings: Settings, teacher: str) -> dict[str, Any]:
    """教师的所有入库文件、历史任务记录与保留的原始上传文件。"""
    jobs = [
        job
        for job in settings.jobs.list(None)
        if job.get("teacher") == teacher
    ]
    jobs.sort(key=_job_order, reverse=True)
    jobs = jobs[:200]
    uploads: list[dict[str, Any]] = []
    seen: set[str] = set()
    for job in jobs:
        job_id = str(job.get("id") or "")
        if not _JOB_ID_RE.fullmatch(job_id) or job_id in seen:
            continue
        seen.add(job_id)
        base = settings.uploads / job_id
        files = _list_files(base)
        if files:
            uploads.append(
                {
                    "job_id": job_id,
                    "status": job.get("status"),
                    "filename": job.get("filename"),
                    "created_at": job.get("created_at"),
                    "files": files,
                }
            )
    return {
        "teacher": teacher,
        "jobs": [_public_job(job) for job in jobs],
        "data_files": _list_files(settings.workspace / "data" / teacher),
        "uploads": uploads,
    }


def _safe_relative_path(value: str) -> Path:
    raw = str(value or "").strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise HTTPException(status_code=400, detail="文件路径不合法")
    relative = Path(raw)
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise HTTPException(status_code=400, detail="文件路径不合法")
    return relative


def _resolve_teacher_file(
    settings: Settings,
    teacher: str,
    *,
    scope: str,
    relative: Path,
    job_id: str = "",
) -> Path:
    if scope == "data":
        base = settings.workspace / "data" / teacher
    elif scope == "upload":
        if not _JOB_ID_RE.fullmatch(job_id or ""):
            raise HTTPException(status_code=404, detail="上传任务不存在")
        job = settings.jobs.get(job_id)
        if job is None or job.get("teacher") != teacher:
            raise HTTPException(status_code=404, detail="上传任务不存在")
        base = settings.uploads / job_id
    else:
        raise HTTPException(status_code=400, detail="文件范围不合法")
    if not base.is_dir():
        raise HTTPException(status_code=404, detail="文件不存在")
    base = base.resolve()
    target = (base / relative).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return target


def _teacher_file_response(path: Path) -> FileResponse:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    suffix = path.suffix.lower()
    if suffix in _TEXT_FILE_SUFFIXES:
        return FileResponse(
            path,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )
    if suffix == ".pdf":
        return FileResponse(path, media_type="application/pdf", headers=headers)
    if suffix in _IMAGE_FILE_TYPES:
        return FileResponse(
            path, media_type=_IMAGE_FILE_TYPES[suffix], headers=headers
        )
    # 其它类型（ZIP、DOCX、HTML、SVG 等）一律作为附件下载
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=path.name,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# 后台任务
# ---------------------------------------------------------------------------


def _cleanup_upload(settings: Settings, job_dir: Path | None) -> None:
    if settings.keep_uploads or job_dir is None:
        return
    shutil.rmtree(job_dir, ignore_errors=True)


async def _save_upload_file(
    upload: UploadFile,
    job_dir: Path,
    index: int,
    *,
    total: dict[str, int],
    limit: int,
    detail: str,
    file_limit: int | None = None,
    file_detail: str = "",
) -> Path | None:
    """流式保存单个上传文件；空文件返回 ``None``。

    ``total`` 是跨文件共享的累计字节数，用于限制一次请求的总大小；
    ``file_limit`` 额外限制单个文件大小（批量上传使用）。
    """
    name = _safe_filename(upload.filename, index)
    dest = job_dir / name
    if dest.exists():
        dest = job_dir / f"{index}_{name}"
    file_size = 0
    try:
        with open(dest, "wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                file_size += len(chunk)
                total["total"] += len(chunk)
                if file_limit is not None and file_size > file_limit:
                    raise HTTPException(
                        status_code=413,
                        detail=file_detail
                        or f"单个文件超过限制（{file_limit // 1048576} MB）",
                    )
                if total["total"] > limit:
                    raise HTTPException(status_code=413, detail=detail)
                handle.write(chunk)
    finally:
        await upload.close()
    if dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        return None
    return dest


def _auto_homepage_enabled() -> bool:
    raw = os.getenv("CHECK_MENTOR_AUTO_HOMEPAGE", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _build_homepage_after_report(
    settings: Settings, teacher: str | None, language: str
) -> tuple[str | None, str]:
    """报告完成后自动生成最新版非官方主页；失败只记录，不阻断报告任务。"""
    name = str(teacher or "").strip()
    if not _auto_homepage_enabled() or not name:
        return None, ""
    if not (settings.workspace / "data" / name).is_dir():
        return None, ""
    try:
        path = build_homepage(
            name,
            workspace_root=settings.workspace,
            refresh=True,
            include_web=True,
            language=language,
            use_llm=True,
        )
        return str(path), ""
    except Exception as exc:  # 主页失败不应让报告任务失败
        logger.exception("Homepage generation after report failed: %s", name)
        return None, str(exc)[:500]


def _run_job(
    settings: Settings,
    job_id: str,
    input_path: Path | None,
    teacher: str | None,
    test_mode: bool,
    language: str,
    use_mineru: str,
    upload_dir: Path | None,
    kind: str = "analyze",
    include_web: bool = True,
) -> None:
    settings.jobs.update(job_id, status="running", started_at=_now())
    try:
        if kind == "homepage":
            if not teacher:
                raise ValueError("生成主页需要教师姓名")
            homepage_path = build_homepage(
                teacher,
                workspace_root=settings.workspace,
                refresh=True,
                include_web=include_web,
                language=language,
                use_llm=True,
            )
            summary = {
                "status": "success",
                "teacher": teacher,
                "homepage": str(homepage_path),
            }
        elif kind == "regenerate":
            if not teacher:
                raise ValueError("重新生成报告需要教师姓名")
            summary = regenerate_report(
                teacher,
                workspace_root=settings.workspace,
                test_mode=test_mode,
                output_language=language,
            )
            homepage, homepage_error = _build_homepage_after_report(
                settings, summary.get("teacher") or teacher, language
            )
            if homepage:
                summary["homepage"] = homepage
            if homepage_error:
                summary["homepage_error"] = homepage_error
        else:
            if input_path is None:
                raise ValueError("缺少待分析的上传文件")
            summary = run_pdf_report(
                input_path=input_path,
                teacher=teacher,
                workspace_root=settings.workspace,
                test_mode=test_mode,
                use_mineru=use_mineru,
                output_language=language,
            )
            homepage, homepage_error = _build_homepage_after_report(
                settings, summary.get("teacher") or teacher, language
            )
            if homepage:
                summary["homepage"] = homepage
            if homepage_error:
                summary["homepage_error"] = homepage_error
        settings.jobs.update(
            job_id,
            status="success",
            teacher=summary.get("teacher") or teacher,
            finished_at=_now(),
            counts=summary.get("counts"),
            report=summary.get("report"),
            dashboard=summary.get("dashboard"),
            homepage=summary.get("homepage"),
            error=None,
        )
        logger.info("Job %s finished successfully", job_id)
    except Exception as exc:  # 任务失败只影响当前任务
        logger.exception("Job %s failed", job_id)
        settings.jobs.update(
            job_id,
            status="failed",
            finished_at=_now(),
            error=str(exc)[:2000] or exc.__class__.__name__,
        )
    finally:
        _cleanup_upload(settings, upload_dir)


def _enqueue_homepage_job(
    settings: Settings,
    teacher: str,
    *,
    include_web: bool = True,
    language: str = "Chinese",
) -> dict[str, Any]:
    """把主页生成加入后台队列（与报告生成共用工作线程与任务存储）。"""
    data_root = settings.workspace / "data" / teacher
    if not data_root.is_dir():
        raise FileNotFoundError("未找到该教师的已入库数据")
    for job in settings.jobs.list(200):
        if (
            job.get("status") in ("queued", "running")
            and job.get("teacher") == teacher
        ):
            raise RuntimeError("该教师已有任务在排队或运行中，请等待完成后重试")

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "kind": "homepage",
        "status": "queued",
        "teacher": teacher,
        "filename": "根据已入库材料生成个人主页",
        "include_web": bool(include_web),
        "created_at": _now(),
        "updated_at": _now(),
    }
    settings.jobs.save(job)
    settings.executor.submit(
        _run_job,
        settings,
        job_id,
        None,
        teacher,
        False,
        language,
        "auto",
        None,
        "homepage",
        bool(include_web),
    )
    return job


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

_INDEX_CSS = """:root{
  --ink:#162033;
  --muted:#5f6b7f;
  --line:#e2e6ee;
  --bg:#f6f7fa;
  --card:#ffffff;
  --accent:#1f4e79;
  --accent-2:#2f6f9f;
  --accent-soft:#eef3f9;
  --green:#166534;
  --warm:#9a5b13;
  --danger:#a12a2a;
  --radius:14px;
  --shadow:0 1px 2px rgba(16,24,40,.04),0 8px 24px rgba(16,24,40,.06);
  --serif:"Noto Serif SC","Songti SC","STSong",Georgia,serif;
  --sans:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:var(--sans);font-size:15px;line-height:1.65;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}

/* Top navigation */
.topbar{position:sticky;top:0;z-index:40;background:rgba(255,255,255,.97);
  border-bottom:1px solid var(--line);backdrop-filter:blur(10px)}
.topbar-inner{max-width:1240px;margin:0 auto;padding:11px clamp(16px,4vw,32px);
  display:flex;align-items:center;gap:20px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;color:var(--ink)}
.brand:hover{text-decoration:none}
.brand-mark{width:38px;height:38px;border-radius:10px;display:block;object-fit:contain;
  background:#fbfbf8;border:0;box-shadow:0 3px 12px rgba(17,18,20,.10)}
.brand-text b{display:block;font-size:15px;line-height:1.2;letter-spacing:.01em}
.brand-text small{display:block;color:var(--muted);font-size:11.5px;line-height:1.35}
.main-nav{display:flex;align-items:center;gap:4px;flex-wrap:wrap;margin-left:auto}
.main-nav a{padding:7px 11px;border-radius:7px;color:var(--muted);font-size:13.5px;font-weight:600}
.main-nav a:hover{background:var(--accent-soft);color:var(--accent);text-decoration:none}
.main-nav a.active{background:var(--accent-soft);color:var(--accent)}
.account{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12.5px;color:var(--muted);
  padding-left:14px;border-left:1px solid var(--line)}
.account form{margin:0}
.account b{color:var(--ink)}
.token{margin:0;font-size:12.5px;color:var(--muted)}
.token summary{cursor:pointer;font-weight:600;color:var(--ink)}
.token .row{display:flex;gap:8px;margin-top:8px}
.token input{min-width:190px}
.notice{margin-top:10px;padding:10px 13px;border-radius:9px;background:#fff8eb;
  border:1px solid #f0dfbd;color:#7a4e0d;font-size:12.5px}

/* Page heading */
.page-head{background:#fff;border-bottom:1px solid var(--line)}
.page-head-inner{max-width:1240px;margin:0 auto;padding:36px clamp(16px,4vw,32px) 30px}
.eyebrow{margin:0 0 8px;font-size:11px;letter-spacing:.18em;text-transform:uppercase;
  color:var(--accent);font-weight:700}
.page-head h1{margin:0;font-family:var(--serif);font-size:clamp(30px,4vw,44px);
  font-weight:600;line-height:1.18;letter-spacing:-.01em}
.page-head .lede{margin:10px 0 0;max-width:780px;color:var(--muted);font-size:14.5px}
.main{max-width:1240px;margin:0 auto;padding:26px clamp(16px,4vw,32px) 64px}

/* Shared blocks */
.section-head{display:flex;justify-content:space-between;align-items:baseline;gap:14px;
  margin:30px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
.section-head:first-child{margin-top:0}
.section-head h2{margin:0;font-family:var(--serif);font-size:22px;font-weight:600}
.section-head .hint{color:var(--muted);font-size:12.5px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:22px;box-shadow:var(--shadow)}
.card h2{margin:0 0 4px;font-family:var(--serif);font-size:20px;font-weight:600}
.card .sub{color:var(--muted);font-size:13px;margin-bottom:16px}
.admin-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px;margin-bottom:18px}
.admin-stat{padding:15px 17px;background:#fff;border:1px solid var(--line);border-radius:12px}
.admin-stat .label{font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);font-weight:800}
.admin-stat .value{font-size:25px;font-weight:800;line-height:1.25;margin-top:3px}
.admin-stat .sub{font-size:11.5px;color:var(--muted);margin-top:2px}
.quota-cell{min-width:120px}
.quota-bar{height:5px;border-radius:999px;background:#edf1f7;overflow:hidden;margin-top:5px}
.quota-bar i{display:block;height:100%;border-radius:999px;background:var(--accent)}
.quota-bar i.warn{background:#b7791f}
.quota-bar i.full{background:var(--danger)}
.model-pill{display:inline-block;padding:2px 7px;border-radius:999px;background:#eef3f9;
  border:1px solid #d6e2ee;color:var(--accent);font-size:11px;font-weight:600;white-space:nowrap}
.audit-note{padding:12px 14px;border-radius:10px;background:#f7faff;border:1px solid #dce7f5;
  color:#33445c;font-size:12.5px;line-height:1.65;margin-bottom:16px}
.upload-grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,.85fr);
  gap:18px;align-items:start;margin-bottom:8px}
.info-stack{display:grid;gap:0}
.info-item{display:grid;grid-template-columns:34px 1fr;gap:12px;padding:13px 0;
  border-top:1px solid var(--line)}
.info-item:first-child{border-top:0;padding-top:0}
.info-index{width:34px;height:34px;border-radius:9px;display:grid;place-items:center;
  background:var(--accent-soft);color:var(--accent);font-weight:700;font-size:12px}
.info-item h3{margin:0 0 3px;font-size:14.5px}
.info-item p{margin:0;color:var(--muted);font-size:13px}

/* Upload form */
.drop{border:2px dashed #cbd5e1;border-radius:12px;padding:26px 18px;text-align:center;
  background:#fafbfd;cursor:pointer;transition:.15s ease}
.drop:hover,.drop.drag{border-color:var(--accent);background:var(--accent-soft)}
.drop b{display:block;font-size:15px;margin-bottom:4px}
.drop span{color:var(--muted);font-size:12.5px}
.field{display:grid;gap:6px;margin-top:14px}
.field label{font-size:12.5px;color:var(--muted);font-weight:600}
input[type=text],input[type=password],select{width:100%;border:1px solid var(--line);
  border-radius:9px;padding:10px 12px;font:inherit;background:#fff;color:var(--ink)}
input[type=text]:focus,input[type=password]:focus,select:focus{
  outline:2px solid rgba(31,78,121,.14);border-color:var(--accent)}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.row>*{flex:1;min-width:150px}
.check{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:13px;margin-top:14px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;padding:10px 18px;
  border:1px solid var(--accent);border-radius:9px;background:var(--accent);color:#fff;
  font:inherit;font-size:13.5px;font-weight:600;cursor:pointer;transition:.15s ease}
.btn:hover{background:#163a5c;text-decoration:none}
.btn:disabled{opacity:.55;cursor:not-allowed}
.btn.ghost{background:#fff;color:var(--accent);border-color:var(--line)}
.btn.ghost:hover{background:var(--accent-soft);border-color:#c7d4e2}
.btn.danger{background:#fff;color:var(--danger);border-color:#e5c4c4}
.btn.small{padding:6px 11px;font-size:12px;border-radius:7px}
.form-actions{margin-top:16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mode-hint{font-size:12px;color:var(--muted);margin-top:6px}
.field.disabled{opacity:.55}
.job{border:1px solid var(--line);border-radius:11px;padding:14px;background:#fbfcfe;margin-top:10px}
.job h3{margin:0;font-size:14.5px}
.job p{margin:6px 0 0;font-size:12.5px;color:var(--muted)}

/* Queue */
.queue-card{padding:18px 20px}
.queue-summary{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.pill{display:inline-block;padding:3px 9px;border-radius:999px;font-size:11.5px;
  font-weight:700;background:#eef2f7;color:#40506a}
.pill b{margin-left:5px}
.pill.queued{background:#fdf4e7;color:#8a5a12}
.pill.running{background:#eaf1f9;color:var(--accent)}
.pill.success{background:#e9f6ee;color:var(--green)}
.pill.failed{background:#fbeaea;color:var(--danger)}
.queue-card .table-wrap{box-shadow:none;margin-top:8px}
.queue-card th,.queue-card td{padding:9px 11px}
.queue-pos{font-weight:700;color:var(--accent);white-space:nowrap}
.queue-file{max-width:230px;word-break:break-all;color:var(--muted);font-size:12.5px}
.queue-error{color:var(--danger);font-size:12px;word-break:break-word;max-width:280px}
.recent{margin-top:14px}
.recent summary{cursor:pointer;font-weight:600;font-size:13px;color:var(--ink)}

/* Tables */
.table-wrap{overflow-x:auto;background:#fff;border:1px solid var(--line);
  border-radius:var(--radius);box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:11px 12px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.05em;background:#fafbfd}
tbody tr:hover{background:#f8fafc}
tbody tr:last-child td{border-bottom:0}
.teacher{font-weight:600;color:var(--ink)}
.muted{color:var(--muted);font-size:12.5px}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;
  font-weight:700;white-space:nowrap}
.badge.ok{background:#e9f6ee;color:var(--green)}
.badge.no{background:#f1f3f7;color:#6b7688}
.actions{display:flex;gap:6px;flex-wrap:wrap}
.empty{padding:26px;text-align:center;color:var(--muted)}
#teacher-body td:nth-child(3){white-space:nowrap}

/* Teacher gallery */
.home-panel{padding-top:4px}
.home-head{display:flex;justify-content:space-between;align-items:flex-end;gap:14px;
  flex-wrap:wrap;margin-bottom:14px}
.home-head h2{margin:0;font-family:var(--serif);font-size:24px;font-weight:600}
.home-head p{margin:4px 0 0;color:var(--muted);font-size:13px}
.home-stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));
  border-top:1px solid var(--line);border-bottom:1px solid var(--line);
  margin-bottom:18px;background:#fff}
.home-stat{padding:14px 18px;border-right:1px solid var(--line);font-size:12.5px;color:var(--muted)}
.home-stat:last-child{border-right:0}
.home-stat b{display:block;font-family:var(--serif);font-size:26px;font-weight:600;
  color:var(--ink);line-height:1.2;margin-bottom:2px}
.home-tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
.home-view-toggle{display:inline-flex;gap:2px;padding:3px;border:1px solid var(--line);
  border-radius:9px;background:#eef2f7}
.home-view-toggle button{border:0;background:transparent;color:var(--muted);font:inherit;
  font-size:12.5px;font-weight:600;padding:7px 13px;border-radius:7px;cursor:pointer}
.home-view-toggle button[aria-pressed="true"]{background:#fff;color:var(--accent);
  box-shadow:0 1px 3px rgba(16,24,40,.12)}
.home-search{position:relative;display:flex;flex:1;min-width:220px;max-width:440px}
.home-search svg{position:absolute;left:13px;top:50%;width:15px;height:15px;
  transform:translateY(-50%);stroke:var(--muted);fill:none;stroke-width:1.6;
  stroke-linecap:round;pointer-events:none}
.home-search:focus-within svg{stroke:var(--accent)}
.home-search input{width:100%;padding-left:38px;padding-right:14px;border:1px solid var(--line);
  border-radius:9px;height:40px;background:#fff}
.home-filters{display:flex;gap:7px;flex-wrap:wrap;align-items:center;margin-bottom:16px}
.home-filter-divider{width:1px;height:26px;background:var(--line);margin:0 3px;align-self:center}
.home-chip{--chip:var(--accent);display:inline-flex;align-items:center;gap:7px;
  border:1px solid var(--line);border-radius:999px;padding:6px 12px;background:#fff;
  color:var(--muted);font:inherit;font-size:12px;font-weight:600;cursor:pointer;
  transition:.15s ease}
.home-chip:hover{border-color:#c7d4e2;color:var(--ink)}
.home-chip[aria-pressed="true"]{background:var(--chip);border-color:var(--chip);color:#fff}
.home-chip .swatch{width:6px;height:6px;border-radius:50%;background:var(--chip)}
.home-chip[aria-pressed="true"] .swatch{background:#fff;opacity:.85}
.home-chip .n{opacity:.65;font-weight:500;font-variant-numeric:tabular-nums}
.home-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px}
.home-group-title{grid-column:1/-1;display:flex;align-items:center;gap:10px;
  margin:16px 0 0;padding-bottom:9px;border-bottom:1px solid var(--line);
  font-family:var(--serif);font-size:21px;font-weight:600;color:var(--ink)}
.home-group-title:first-child{margin-top:0}
.home-group-title .group-dot{width:7px;height:7px;border-radius:50%;
  background:var(--dept,var(--accent));flex:0 0 auto}
.home-group-title .group-index{font-family:var(--sans);font-size:10px;
  letter-spacing:.12em;color:var(--muted);font-weight:600}
.home-group-title .group-name{flex:1}
.home-group-title .hint{margin-left:auto;font-family:var(--sans);font-size:11.5px;
  color:var(--muted);font-weight:400}
.home-card{--dept:var(--accent);background:#fff;border:1px solid var(--line);
  border-radius:12px;padding:16px;display:flex;flex-direction:column;gap:10px;
  box-shadow:0 1px 2px rgba(16,24,40,.03);
  transition:border-color .15s ease,box-shadow .15s ease,transform .15s ease}
.home-card:hover{transform:translateY(-2px);box-shadow:0 10px 26px rgba(16,24,40,.08);
  border-color:color-mix(in srgb,var(--dept) 32%,var(--line))}
.home-card-top{display:flex;gap:11px;align-items:flex-start}
.home-avatar{width:42px;height:42px;border-radius:10px;display:grid;place-items:center;
  flex:0 0 auto;background:color-mix(in srgb,var(--dept) 10%,#fff);
  border:1px solid color-mix(in srgb,var(--dept) 30%,#fff);
  color:color-mix(in srgb,var(--dept) 85%,#000);
  font-family:var(--serif);font-size:19px;font-weight:600}
.home-card h3{margin:0;font-size:16px;line-height:1.35}
.home-card h3 a{color:var(--ink)}
.home-aff{margin:2px 0 0;display:flex;align-items:center;gap:6px;
  color:var(--muted);font-size:12px}
.home-aff .aff-dot{width:4px;height:4px;border-radius:50%;
  background:var(--dept);flex:0 0 auto}
.home-status{margin-left:auto}
.home-tagline{margin:0;color:#46536b;font-size:13px;line-height:1.6;min-height:41px;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.home-tags{display:flex;gap:5px;flex-wrap:wrap}
.home-tag{display:inline-block;padding:2px 8px;border-radius:5px;font-size:11px;
  font-weight:600;background:#f1f4f8;color:#46536b;max-width:100%;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.home-card-foot{margin-top:auto;padding-top:10px;border-top:1px solid var(--line);
  display:flex;gap:10px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:12px}
.home-card-foot .actions{margin-left:auto}
.home-empty{grid-column:1/-1;background:#fff;border:1px dashed #cbd5e1;
  border-radius:12px;padding:34px;text-align:center;color:var(--muted)}

/* 导师星图 */
.home-map-panel{position:relative;margin-bottom:22px;border:1px solid #162b44;border-radius:16px;
  overflow:hidden;background:linear-gradient(155deg,#071321 0%,#0a1c31 52%,#06101d 100%);
  box-shadow:0 18px 50px rgba(10,26,47,.18);color:#dce9fb}
.home-map-panel[hidden],.home-grid[hidden]{display:none!important}
.starmap-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;
  flex-wrap:wrap;padding:16px 20px;border-bottom:1px solid rgba(126,165,211,.16);
  background:linear-gradient(180deg,rgba(255,255,255,.035),rgba(255,255,255,0))}
.starmap-head h3{margin:0;font-family:var(--serif);font-size:21px;font-weight:600;
  letter-spacing:.02em;color:#f5f9ff}
.starmap-head p{margin:4px 0 0;color:#8fa8c5;font-size:12px}
.starmap-tools{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.starmap-zoom-label{font-size:11px;color:#8fa8c5;min-width:42px;text-align:right;
  font-variant-numeric:tabular-nums}
.starmap-btn{border:1px solid rgba(142,180,225,.24);background:rgba(255,255,255,.045);
  color:#dce9fb;border-radius:7px;padding:6px 10px;font:inherit;font-size:12px;
  cursor:pointer;min-width:30px}
.starmap-btn:hover{background:rgba(126,179,234,.16);border-color:rgba(142,195,245,.5)}
.starmap-stage{position:relative;height:min(68vh,690px);min-height:520px;overflow:hidden;
  background:
    radial-gradient(circle at 50% 46%,rgba(45,96,151,.24),transparent 42%),
    radial-gradient(circle at 20% 15%,rgba(52,120,168,.14),transparent 32%),
    radial-gradient(circle at 82% 78%,rgba(115,82,157,.12),transparent 34%),
    #06111f;
  user-select:none;touch-action:none}
#home-starmap-canvas{position:absolute;inset:0;display:block;width:100%;height:100%;
  z-index:1;cursor:crosshair;touch-action:none}
#home-starmap-canvas.is-dragging{cursor:grabbing}
#home-starmap-canvas.is-hovering{cursor:pointer}
.starmap-bgstar{fill:#d9e9ff;opacity:.38}
.starmap-orbit{fill:none;stroke:#6f9cc9;stroke-width:1;opacity:.12}
.starmap-orbit.inner{stroke-dasharray:2 9;opacity:.2}
.starmap-edge{fill:none;stroke-linecap:round;transition:opacity .18s ease,stroke-opacity .18s ease}
.starmap-edge.root-edge{stroke-dasharray:5 7;animation:starmap-dash 24s linear infinite}
.starmap-edge.teacher-edge{opacity:.52}
.starmap-node{cursor:pointer;transition:opacity .2s ease}
.starmap-node .node-halo{transition:opacity .2s ease,r .2s ease}
.starmap-node .node-label{font-family:var(--sans);font-size:12.5px;font-weight:600;
  fill:#dbe9ff;stroke:#06111f;stroke-width:3.2px;paint-order:stroke;letter-spacing:.01em;
  transition:fill .15s ease}
.starmap-node.is-approved .node-label{fill:#ffe6a8}
.starmap-node .node-star{transition:fill .15s ease,transform .2s ease;
  transform-box:fill-box;transform-origin:center}
.starmap-node:hover .node-halo,.starmap-node:focus .node-halo{opacity:.82!important}
.starmap-node:hover .node-label,.starmap-node:focus .node-label{fill:#fff}
.starmap-node:hover .node-star{transform:scale(1.18)}
.starmap-node:focus{outline:none}
.starmap-node.is-selected .node-halo{opacity:1!important}
.starmap-node.is-selected .node-label{fill:#fff;font-weight:800}
.starmap-node.is-selected .node-star{transform:scale(1.23)}
.starmap-node.is-filtered{opacity:.13;pointer-events:none}
.starmap-edge.is-filtered{opacity:.035!important}
.starmap-edge.is-hot{opacity:.92!important;stroke-width:1.5}
.starmap-node.is-hovered .node-label{fill:#fff}
.starmap-root-title{font-family:var(--serif);fill:#fff7dc;font-size:16px;font-weight:700;
  paint-order:stroke;stroke:#071321;stroke-width:3px;pointer-events:none}
.starmap-root-sub{font-family:var(--sans);fill:#c8d9ed;font-size:8px;letter-spacing:.16em;
  pointer-events:none}
.starmap-dept-label{font-family:var(--sans);fill:#dce9fb;font-size:13px;font-weight:700;
  paint-order:stroke;stroke:#06111f;stroke-width:3px;pointer-events:none}
.starmap-dept-count{font-family:var(--sans);fill:#f7fbff;font-size:10px;font-weight:800;
  pointer-events:none;paint-order:stroke;stroke:#06111f;stroke-width:1.8px}
.starmap-detail{position:absolute;top:16px;right:16px;width:min(318px,calc(100% - 32px));
  max-height:calc(100% - 32px);overflow:auto;padding:15px 16px;border:1px solid rgba(135,181,230,.32);
  border-radius:14px;background:rgba(6,18,32,.94);color:#e8f1ff;
  box-shadow:0 16px 46px rgba(0,0,0,.35);backdrop-filter:blur(14px);z-index:4}
.starmap-detail[hidden]{display:none}
.starmap-detail h4{margin:0 0 3px;font-family:var(--serif);font-size:19px;color:#fff7dc}
.starmap-detail .starmap-detail-sub{color:#9fb7d3;font-size:11.5px;line-height:1.55}
.starmap-detail .starmap-detail-tags{display:flex;gap:5px;flex-wrap:wrap;margin:10px 0}
.starmap-detail .starmap-tag{font-size:10.5px;padding:2px 7px;border-radius:5px;
  color:#bcd5f1;background:rgba(120,170,225,.13);border:1px solid rgba(130,180,235,.18)}
.starmap-detail .starmap-detail-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:12px}
.starmap-detail .btn{font-size:11.5px;padding:6px 10px;text-decoration:none}
.starmap-detail .btn.ghost{background:rgba(255,255,255,.04);border-color:rgba(160,200,240,.32);color:#dbe9ff}
.starmap-detail .btn.ghost:hover{background:rgba(120,180,240,.16);text-decoration:none}
.starmap-detail .starmap-close{position:absolute;top:9px;right:10px;border:0;background:transparent;
  color:#8fa8c5;font-size:18px;line-height:1;cursor:pointer;padding:3px}
.starmap-detail .starmap-close:hover{color:#fff}
.starmap-detail .starmap-status{display:inline-block;margin-top:7px;padding:2px 8px;
  border-radius:999px;font-size:10.5px;font-weight:700}
.starmap-detail .starmap-status.ok{background:rgba(245,199,92,.16);color:#ffe6a8;border:1px solid rgba(245,199,92,.28)}
.starmap-detail .starmap-status.no{background:rgba(127,179,234,.12);color:#bcd5f1;border:1px solid rgba(127,179,234,.22)}
.starmap-detail .starmap-dept-list{display:flex;flex-direction:column;gap:4px;margin-top:10px}
.starmap-dept-link{border:1px solid rgba(135,181,230,.16);background:rgba(255,255,255,.035);
  color:#dbe9ff;border-radius:6px;padding:5px 8px;text-align:left;font:inherit;font-size:11.5px;
  cursor:pointer;display:flex;justify-content:space-between;gap:8px}
.starmap-dept-link:hover{background:rgba(120,180,240,.14)}
.starmap-tooltip{position:absolute;z-index:5;pointer-events:none;transform:translate(-50%,calc(-100% - 14px));
  padding:6px 9px;border:1px solid rgba(135,181,230,.26);border-radius:7px;
  background:rgba(6,18,32,.95);color:#e8f1ff;font-size:11.5px;line-height:1.45;
  box-shadow:0 8px 24px rgba(0,0,0,.3);white-space:nowrap}
.starmap-tooltip[hidden]{display:none}
.starmap-tooltip b{color:#fff7dc}
.starmap-tooltip .muted{color:#9fb7d3;font-size:10.5px;display:block}
.starmap-loading{position:absolute;inset:0;display:grid;place-items:center;color:#9fb7d3;
  background:rgba(6,17,31,.8);font-size:13px;z-index:3}
.starmap-loading[hidden],.starmap-empty[hidden]{display:none}
.starmap-empty{position:absolute;inset:0;display:grid;place-items:center;color:#c5d7eb;
  background:rgba(6,17,31,.72);font-size:13.5px;z-index:3}
.starmap-legend{display:flex;gap:15px;align-items:center;flex-wrap:wrap;padding:10px 20px;
  border-top:1px solid rgba(126,165,211,.14);color:#8fa8c5;font-size:11px}
.starmap-legend span{display:inline-flex;align-items:center;gap:6px}
.starmap-legend i{width:7px;height:7px;border-radius:50%;display:inline-block}
.legend-approved{background:#ffd166;box-shadow:0 0 8px rgba(255,209,102,.8)}
.legend-pending{background:#7fb3ea;box-shadow:0 0 7px rgba(127,179,234,.55)}
@keyframes starmap-dash{to{stroke-dashoffset:-220}}
@keyframes starmap-twinkle{0%,100%{opacity:.25}50%{opacity:.68}}
.starmap-bgstar.twinkle{animation:starmap-twinkle 4.5s ease-in-out infinite}
@media(prefers-reduced-motion:reduce){
  .starmap-edge.root-edge,.starmap-bgstar.twinkle{animation:none}
  .starmap-node,.starmap-node .node-label,.starmap-node .node-star{transition:none}
}
@media(max-width:720px){
  .starmap-head{padding:13px 14px}
  .starmap-head h3{font-size:18px}
  .starmap-stage{height:62vh;min-height:450px}
  .starmap-detail{left:12px;right:12px;top:auto;bottom:12px;width:auto;max-height:46%}
}

.diff{border:1px solid var(--line);border-radius:9px;background:#fff;overflow:auto;
  max-height:62vh;font:12px/1.6 ui-monospace,"SFMono-Regular",Consolas,monospace}
.diff-line{padding:2px 10px;white-space:pre-wrap;word-break:break-word}
.diff-add{background:#e6ffec;color:#0a5c2b}
.diff-del{background:#ffebe9;color:#8a1c1c}
.diff-meta{background:#f1f5f9;color:#47607a;font-weight:600}
.diff-context{color:#4b5563}
.report-body{font-size:14px;line-height:1.8;color:#253247}
.report-body h1{font-family:var(--serif);font-size:26px;margin:0 0 16px;padding-bottom:9px;border-bottom:1px solid var(--line)}
.report-body h2{font-family:var(--serif);font-size:20px;margin:26px 0 10px}
.report-body h3{font-size:16px;margin:20px 0 8px}
.report-body p{margin:0 0 12px}
.report-body ul,.report-body ol{padding-left:22px;margin:0 0 12px}
.report-body li{margin:4px 0}
.report-body table{border-collapse:collapse;width:100%;margin:12px 0;font-size:12.5px}
.report-body th,.report-body td{border:1px solid var(--line);padding:7px 9px;text-align:left}
.report-body blockquote{margin:12px 0;padding:9px 14px;border-left:3px solid var(--accent);background:var(--accent-soft)}
.report-body code{background:#eef2f7;border-radius:4px;padding:1px 5px}

body[data-admin="0"] .admin-only{display:none!important}
body[data-reviewer="1"] .admin-only{display:none!important}

.site-foot{border-top:1px solid var(--line);background:#fff;margin-top:40px}
.site-foot-inner{max-width:1240px;margin:0 auto;padding:18px clamp(16px,4vw,32px) 24px;
  display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;
  color:var(--muted);font-size:12px}
.site-foot a{color:var(--accent)}

@media(max-width:900px){
  .upload-grid{grid-template-columns:1fr}
  .home-stats{grid-template-columns:repeat(2,minmax(0,1fr))}
  .home-stat{border-bottom:1px solid var(--line)}
  .home-stat:nth-child(2n){border-right:0}
  .home-stat:last-child{border-bottom:0}
}
@media(max-width:620px){
  .topbar-inner{gap:10px}
  .main-nav{width:100%;margin-left:0}
  .account{width:100%;border-left:0;padding-left:0}
  .page-head-inner{padding-top:28px}
  .home-grid{grid-template-columns:1fr}
  .home-stat{padding:12px 14px}
  .home-stat b{font-size:22px}
}


/* --------------------------------------------------------------------------
   Full-screen immersive gallery (landing page)
   -------------------------------------------------------------------------- */
body[data-page="gallery"]{height:100vh;overflow:hidden;background:#050d18}
body[data-page="gallery"] .topbar{position:fixed;inset:0 0 auto;z-index:120;
  background:linear-gradient(180deg,rgba(3,10,20,.9) 0%,rgba(3,10,20,.5) 62%,transparent 100%);
  border-bottom:0;backdrop-filter:blur(14px)}
body[data-page="gallery"] .topbar-inner{max-width:none;padding:15px clamp(18px,3vw,36px)}
body[data-page="gallery"] .brand{color:#f3f8ff}
body[data-page="gallery"] .brand-text small{color:#8ba5c1}
body[data-page="gallery"] .brand-mark{background:#fbfbf8;
  box-shadow:0 6px 22px rgba(0,0,0,.28)}
body[data-page="gallery"] .main-nav a{color:#a8bfd8}
body[data-page="gallery"] .main-nav a:hover{background:rgba(125,178,234,.13);color:#fff}
body[data-page="gallery"] .main-nav a.active{background:rgba(255,255,255,.1);color:#fff}
body[data-page="gallery"] .account{color:#91abc7;border-left-color:rgba(138,177,219,.22)}
body[data-page="gallery"] .account b{color:#eef5ff}
body[data-page="gallery"] .account a{color:#c8dcf0}
body[data-page="gallery"] .topbar .btn.ghost{background:rgba(255,255,255,.055);
  border-color:rgba(150,190,235,.24);color:#dce9fb}
body[data-page="gallery"] .topbar .btn.ghost:hover{background:rgba(126,179,234,.16);border-color:rgba(160,200,240,.5)}
body[data-page="gallery"] .page-head,body[data-page="gallery"] .site-foot{display:none!important}
body[data-page="gallery"] .main{max-width:none;margin:0;padding:0;height:100vh;overflow:hidden;background:#06111f}
body[data-page="gallery"] .home-panel{position:relative;height:100vh;width:100%;padding:0;margin:0}

/* map layer fills the viewport */
body[data-page="gallery"] .home-map-panel{position:absolute;inset:0;margin:0;border:0;
  border-radius:0;box-shadow:none;background:linear-gradient(155deg,#071321 0%,#0a1c31 52%,#06101d 100%)}
body[data-page="gallery"] .starmap-stage{position:absolute;inset:0;height:auto;min-height:0}
body[data-page="gallery"] .starmap-stage::after{content:"";position:absolute;inset:0;
  pointer-events:none;z-index:2;
  background:radial-gradient(ellipse at 50% 48%,transparent 34%,rgba(3,9,17,.18) 68%,rgba(2,7,13,.58) 100%)}
body[data-page="gallery"] #home-starmap-canvas{z-index:1}
body[data-page="gallery"] .starmap-detail,
body[data-page="gallery"] .starmap-tooltip,
body[data-page="gallery"] .starmap-loading,
body[data-page="gallery"] .starmap-empty{z-index:6}
body[data-page="gallery"] .starmap-tooltip{z-index:9}

/* floating title and controls */
body[data-page="gallery"] .starmap-head{position:absolute;top:var(--gallery-title-top,88px);left:clamp(20px,3vw,42px);
  right:clamp(20px,3vw,42px);z-index:8;display:flex;align-items:flex-start;
  justify-content:space-between;gap:20px;padding:0;border:0;background:none;
  pointer-events:none}
body[data-page="gallery"] .starmap-head > div:first-child{pointer-events:auto;max-width:680px}
body[data-page="gallery"] .starmap-head h3{font-family:var(--serif);font-size:clamp(26px,3.1vw,42px);
  font-weight:600;letter-spacing:.055em;line-height:1.24;color:#fff8e8;
  text-shadow:0 2px 26px rgba(0,0,0,.55),0 0 38px rgba(222,184,101,.14)}
body[data-page="gallery"] .starmap-head h3::before{content:"PEKING UNIVERSITY · SCHOOL OF PHYSICS";
  display:block;margin-bottom:9px;font-family:var(--sans);font-size:10px;font-weight:700;
  letter-spacing:.28em;color:#c4a35b;text-shadow:none}
body[data-page="gallery"] .starmap-head p{max-width:560px;margin-top:8px;color:#93abc5;
  font-size:12.5px;line-height:1.7;letter-spacing:.03em;text-shadow:0 1px 14px rgba(0,0,0,.5)}
body[data-page="gallery"] .starmap-tools{pointer-events:auto;display:flex;align-items:center;
  gap:7px;padding:7px 9px;border:1px solid rgba(143,183,226,.2);border-radius:11px;
  background:rgba(7,20,35,.56);backdrop-filter:blur(16px);box-shadow:0 10px 32px rgba(0,0,0,.18)}
body[data-page="gallery"] .starmap-zoom-label{color:#9eb6cf}
body[data-page="gallery"] .starmap-btn{background:rgba(255,255,255,.045);
  border-color:rgba(150,190,232,.22);color:#e2edfb}
body[data-page="gallery"] .starmap-btn:hover{background:rgba(126,179,234,.18);border-color:rgba(160,200,240,.5)}

/* compact floating statistics and status */
body[data-page="gallery"] .home-head{position:absolute;top:var(--gallery-hint-top,267px);left:clamp(20px,3vw,42px);
  z-index:8;margin:0;padding:0;display:block;pointer-events:none}
body[data-page="gallery"] .home-head > div{display:none}
body[data-page="gallery"] .home-head #home-hint{display:block;color:#849db8;font-size:11px;
  letter-spacing:.06em;text-shadow:0 1px 12px rgba(0,0,0,.65)}
body[data-page="gallery"] .home-stats{position:absolute;top:var(--gallery-stats-top,205px);left:clamp(20px,3vw,42px);
  z-index:8;display:flex;align-items:stretch;gap:0;width:auto;max-width:calc(100vw - 40px);
  padding:8px 4px;border:1px solid rgba(135,176,220,.18);border-radius:12px;
  background:rgba(7,20,35,.5);backdrop-filter:blur(16px);box-shadow:0 12px 36px rgba(0,0,0,.18)}
body[data-page="gallery"] .home-stat{padding:1px 16px;border-right:1px solid rgba(135,176,220,.14);
  color:#8ea8c3;font-size:10.5px;letter-spacing:.04em;background:none;border-bottom:0}
body[data-page="gallery"] .home-stat:last-child{border-right:0}
body[data-page="gallery"] .home-stat b{display:inline;margin:0 5px 0 0;font-family:var(--serif);
  font-size:20px;font-weight:600;color:#f3e5bd;line-height:1;letter-spacing:0}
body[data-page="gallery"] .home-tools{position:fixed;left:clamp(18px,3vw,42px);bottom:24px;
  z-index:90;width:auto;max-width:calc(100vw - 36px);margin:0;padding:7px;
  border:1px solid rgba(143,183,226,.2);border-radius:13px;background:rgba(7,20,35,.62);
  backdrop-filter:blur(18px);box-shadow:0 14px 38px rgba(0,0,0,.25);gap:7px}
body[data-page="gallery"] .home-search{min-width:240px;max-width:310px}
body[data-page="gallery"] .home-search input{height:36px;border-color:rgba(143,183,226,.2);
  background:rgba(255,255,255,.055);color:#e7f0fb;font-size:12.5px}
body[data-page="gallery"] .home-search input::placeholder{color:#829bb6}
body[data-page="gallery"] .home-search svg{stroke:#829bb6}
body[data-page="gallery"] .home-view-toggle{background:rgba(255,255,255,.055);
  border-color:rgba(143,183,226,.18)}
body[data-page="gallery"] .home-view-toggle button{color:#9fb7d0;font-size:11.5px;padding:6px 10px}
body[data-page="gallery"] .home-view-toggle button[aria-pressed="true"]{background:rgba(255,255,255,.12);
  color:#fff;box-shadow:none}
body[data-page="gallery"] .home-tools .btn.ghost{background:rgba(255,255,255,.045);
  border-color:rgba(150,190,232,.22);color:#dbe9f8}
body[data-page="gallery"] .home-tools .btn.ghost:hover{background:rgba(126,179,234,.16)}
body[data-page="gallery"] .home-filters{position:fixed;left:clamp(18px,3vw,42px);bottom:84px;
  z-index:90;display:flex;flex-wrap:nowrap;gap:6px;max-width:calc(100vw - 36px);
  margin:0;padding:7px;overflow-x:auto;overflow-y:hidden;scrollbar-width:none;
  border:1px solid rgba(143,183,226,.16);border-radius:11px;background:rgba(7,20,35,.5);
  backdrop-filter:blur(16px)}
body[data-page="gallery"] .home-filters::-webkit-scrollbar{display:none}
body[data-page="gallery"] .home-filter-divider{height:19px;background:rgba(143,183,226,.2);flex:0 0 auto}
body[data-page="gallery"] .home-chip{padding:5px 9px;border-color:rgba(143,183,226,.16);
  background:rgba(255,255,255,.045);color:#a9c0d8;font-size:11px;white-space:nowrap}
body[data-page="gallery"] .home-chip:hover{border-color:rgba(160,200,240,.4);color:#fff;background:rgba(126,179,234,.12)}
body[data-page="gallery"] .home-chip[aria-pressed="true"]{background:rgba(214,175,88,.18);
  border-color:rgba(232,198,120,.45);color:#ffe8b0}
body[data-page="gallery"] .home-chip[aria-pressed="true"] .n{color:#f3d48b}
body[data-page="gallery"] .home-chip .swatch{box-shadow:0 0 7px currentColor}
body[data-page="gallery"] .starmap-legend{position:fixed;right:clamp(18px,3vw,42px);bottom:24px;
  z-index:90;border:1px solid rgba(143,183,226,.16);border-radius:11px;
  padding:9px 13px;background:rgba(7,20,35,.5);backdrop-filter:blur(16px);
  color:#8fa8c4;font-size:10.5px}
body[data-page="gallery"] .starmap-detail{top:168px;right:clamp(20px,3vw,42px);width:min(330px,calc(100vw - 40px));
  max-height:calc(100vh - 260px)}

/* cinematic entrance */
@keyframes gallery-rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:translateY(0)}}
body[data-page="gallery"] .starmap-head{animation:gallery-rise .9s cubic-bezier(.2,.7,.2,1) both}
body[data-page="gallery"] .home-stats{animation:gallery-rise .9s .08s cubic-bezier(.2,.7,.2,1) both}
body[data-page="gallery"] .home-head{animation:gallery-rise .9s .14s cubic-bezier(.2,.7,.2,1) both}
body[data-page="gallery"] .home-filters{animation:gallery-rise .9s .2s cubic-bezier(.2,.7,.2,1) both}
body[data-page="gallery"] .home-tools{animation:gallery-rise .9s .26s cubic-bezier(.2,.7,.2,1) both}
body[data-page="gallery"] .starmap-legend{animation:gallery-rise .9s .3s cubic-bezier(.2,.7,.2,1) both}
@media(prefers-reduced-motion:reduce){
  body[data-page="gallery"] .starmap-head,
  body[data-page="gallery"] .home-stats,
  body[data-page="gallery"] .home-head,
  body[data-page="gallery"] .home-filters,
  body[data-page="gallery"] .home-tools,
  body[data-page="gallery"] .starmap-legend{animation:none}
}

/* full-screen card library */
body[data-page="gallery"] .home-grid:not([hidden]){position:fixed;inset:0;z-index:70;
  max-width:none;overflow-y:auto;background:
    radial-gradient(circle at 12% 8%,rgba(219,230,247,.6),transparent 32%),
    #f4f6fa;
  padding:94px clamp(18px,4vw,48px) 170px;box-shadow:none}
body[data-page="gallery"] .home-grid .home-group-title:first-child{margin-top:0}
body[data-page="gallery"][data-gallery-view="cards"] .topbar{background:rgba(255,255,255,.97);
  border-bottom:1px solid var(--line);backdrop-filter:blur(14px)}
body[data-page="gallery"][data-gallery-view="cards"] .brand{color:var(--ink)}
body[data-page="gallery"][data-gallery-view="cards"] .brand-text small{color:var(--muted)}
body[data-page="gallery"][data-gallery-view="cards"] .brand-mark{background:#fbfbf8;
  box-shadow:0 3px 12px rgba(17,18,20,.10)}
body[data-page="gallery"][data-gallery-view="cards"] .main-nav a{color:var(--muted)}
body[data-page="gallery"][data-gallery-view="cards"] .main-nav a.active{background:var(--accent-soft);color:var(--accent)}
body[data-page="gallery"][data-gallery-view="cards"] .account{color:var(--muted);border-left-color:var(--line)}
body[data-page="gallery"][data-gallery-view="cards"] .account b{color:var(--ink)}
body[data-page="gallery"][data-gallery-view="cards"] .topbar .btn.ghost{background:#fff;
  border-color:var(--line);color:var(--accent)}
body[data-page="gallery"][data-gallery-view="cards"] .topbar .btn.ghost:hover{background:var(--accent-soft)}

/* small screens: reduce overlays but keep the immersive canvas */
@media(max-width:900px){
  body[data-page="gallery"] .topbar-inner{flex-wrap:nowrap;overflow-x:auto;gap:12px;
    padding:10px 14px;scrollbar-width:none}
  body[data-page="gallery"] .topbar-inner::-webkit-scrollbar{display:none}
  body[data-page="gallery"] .brand{flex:0 0 auto}
  body[data-page="gallery"] .brand-text small{display:none}
  body[data-page="gallery"] .main-nav{width:auto;margin-left:auto;flex-wrap:nowrap}
  body[data-page="gallery"] .main-nav a{flex:0 0 auto;white-space:nowrap}
  body[data-page="gallery"] .account{width:auto;border-left:0;padding-left:0;
    flex-wrap:nowrap;white-space:nowrap}
  body[data-page="gallery"] .starmap-head{left:18px;right:18px;display:block}
  body[data-page="gallery"] .starmap-head h3{font-size:23px;letter-spacing:.03em;margin:0}
  body[data-page="gallery"] .starmap-head h3::before{font-size:8px;letter-spacing:.2em;margin-bottom:7px}
  body[data-page="gallery"] .starmap-head p{display:none}
  body[data-page="gallery"] .starmap-tools{margin-top:9px;display:inline-flex}
  body[data-page="gallery"] .home-stats,body[data-page="gallery"] .home-head{display:none!important}
  body[data-page="gallery"] .home-tools{left:14px;right:14px;bottom:14px;max-width:none}
  body[data-page="gallery"] .home-search{flex:1;min-width:0;max-width:none}
  body[data-page="gallery"] .home-filters{left:14px;right:14px;bottom:74px;max-width:none}
  body[data-page="gallery"] .starmap-legend{display:none}
  body[data-page="gallery"] .starmap-detail{top:auto;left:14px;right:14px;bottom:140px;
    width:auto;max-height:44vh}
  body[data-page="gallery"] .home-grid:not([hidden]){padding-top:86px;padding-bottom:150px}
}
"""

GITHUB_URL = "https://github.com/Srusru6/Check-Mentor-finnal"

_GALLERY_HTML = """
<section class="home-panel" id="home">
  <div class="home-head">
    <div>
      <h2>按院系浏览导师</h2>
      <p>非官方 AI 介绍主页 · 可包含公开网络信息 · 与官方报告分开生成</p>
    </div>
    <span class="hint" id="home-hint" aria-live="polite">加载中…</span>
  </div>
  <div class="home-stats">
    <span class="home-stat"><b id="home-teacher-count">0</b>位导师</span>
    <span class="home-stat"><b id="home-dept-count">0</b>个院系</span>
    <span class="home-stat"><b id="home-approved-count">0</b>位已通过</span>
    <span class="home-stat"><b id="home-paper-count">0</b>篇论文</span>
    <span class="home-stat"><b id="home-built-count">0</b>个主页已生成</span>
  </div>
  <div class="home-tools">
    <label class="home-search" for="home-search">
      <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.6-3.6"></path></svg>
      <input id="home-search" type="text" placeholder="搜索姓名、院系或研究方向" autocomplete="off">
    </label>
    <div class="home-view-toggle" id="home-view-toggle" role="group" aria-label="主页视图">
      <button type="button" data-home-view="map" aria-pressed="true">星图</button>
      <button type="button" data-home-view="cards" aria-pressed="false">卡片</button>
    </div>
    <button class="btn ghost small admin-only" id="rebuild-homepages" type="button">重建全部主页</button>
  </div>
  <div class="home-filters" id="home-filters" role="group" aria-label="按院系与通过状态筛选"></div>
  <section class="home-map-panel" id="home-map-panel" aria-label="北京大学物理学院导师星图">
    <div class="starmap-head">
      <div>
        <h3>北京大学物理学院 · 导师星图</h3>
        <p>学院为总中心，各系所为分中心 · 悬停查看，单击选择并放大</p>
      </div>
      <div class="starmap-tools">
        <span class="starmap-zoom-label" id="starmap-zoom-label">100%</span>
        <button class="starmap-btn" type="button" data-starmap-zoom="in" aria-label="放大">＋</button>
        <button class="starmap-btn" type="button" data-starmap-zoom="out" aria-label="缩小">－</button>
        <button class="starmap-btn" type="button" data-starmap-zoom="reset">重置视图</button>
      </div>
    </div>
    <div class="starmap-stage" id="starmap-stage">
      <canvas id="home-starmap-canvas" role="img" aria-label="北京大学物理学院各系所与导师关系水面星图"></canvas>
      <div class="starmap-loading" id="starmap-loading">正在绘制导师星图…</div>
      <div class="starmap-tooltip" id="starmap-tooltip" hidden></div>
      <aside class="starmap-detail" id="starmap-detail" hidden></aside>
      <div class="starmap-empty" id="starmap-empty" hidden>暂无导师数据</div>
    </div>
    <div class="starmap-legend">
      <span><i class="legend-approved"></i>已通过</span>
      <span><i class="legend-pending"></i>未通过</span>
      <span>滚轮缩放 · 拖拽平移 · 单击选择 · 双击进入主页</span>
    </div>
  </section>
  <div class="home-grid" id="home-grid" hidden>
    <div class="home-empty">加载中…</div>
  </div>
</section>
"""

_UPLOAD_HTML = """
<div class="upload-grid">
  <section class="card">
    <h2>生成新报告</h2>
    <div class="sub">支持 PDF、ZIP 提交包、Markdown / 文本。批量模式下每个文件作为一份独立提交，按顺序排队处理。</div>
    <form id="upload-form">
      <div class="drop" id="drop">
        <b>点击选择文件，或拖拽到此处</b>
        <span id="file-label">PDF / ZIP / MD / TXT / JSON / DOCX</span>
        <input id="files" type="file" name="files" multiple hidden
               accept=".pdf,.zip,.md,.markdown,.txt,.json,.docx">
      </div>
      <div class="row">
        <div class="field" id="teacher-field">
          <label for="teacher">教师姓名（可选，默认从提交包推导）</label>
          <input id="teacher" type="text" name="teacher" maxlength="80" placeholder="例如：张三">
        </div>
        <div class="field">
          <label for="mode">提交模式</label>
          <select id="mode" name="mode">
            <option value="single" selected>单个提交（多文件合并为一份）</option>
            <option value="batch">批量提交（每个文件独立排队）</option>
          </select>
        </div>
        <div class="field">
          <label for="language">报告语言</label>
          <select id="language" name="language">
            <option value="Chinese" selected>中文</option>
            <option value="English">English</option>
          </select>
        </div>
      </div>
      <div class="mode-hint" id="mode-hint"></div>
      <label class="check"><input type="checkbox" name="test_mode"> 快速模式（仅处理少量论文，用于验证）</label>
      <div class="form-actions">
        <button class="btn" type="submit" id="submit-btn">开始生成</button>
        <span class="muted" id="form-hint"></span>
      </div>
    </form>
  </section>

  <aside class="card">
    <h2>处理流程</h2>
    <div class="sub">从原始论文到非官方主页与官方报告，两条流程独立完成。</div>
    <div class="info-stack">
      <div class="info-item">
        <span class="info-index">01</span>
        <div><h3>原文优先</h3><p>PDF 自动转 Markdown；只有 DOI / arXiv 时自动获取开放全文，再基于原文分析。</p></div>
      </div>
      <div class="info-item">
        <span class="info-index">02</span>
        <div><h3>教师要求最高优先级</h3><p>提交包中的研究方向、招生期望会注入全部分析提示词，论文信息作为事实依据。</p></div>
      </div>
      <div class="info-item">
        <span class="info-index">03</span>
        <div><h3>个人主页 + 官方报告</h3><p>AI 基于提交材料与公开信息生成非官方个人主页；官方报告独立生成，仅陈述研究事实。</p></div>
      </div>
    </div>
  </aside>
</div>

<div class="section-head" id="queue-section">
  <h2>处理队列</h2>
  <span class="hint" id="queue-hint">加载中…</span>
</div>
<section class="card queue-card" id="queue-card">
  <div class="queue-summary">
    <span class="pill running">处理中<b id="q-running">0</b></span>
    <span class="pill queued">排队<b id="q-queued">0</b></span>
    <span class="pill success">完成<b id="q-success">0</b></span>
    <span class="pill failed">失败<b id="q-failed">0</b></span>
    <span class="muted" id="q-workers"></span>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>队列</th><th>教师</th><th>文件</th><th>状态</th><th>提交时间</th><th>操作</th></tr></thead>
      <tbody id="queue-body"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>
  <details class="recent" id="recent-wrap" hidden>
    <summary>最近完成（<span id="recent-count">0</span>）</summary>
    <div class="table-wrap">
      <table>
        <thead><tr><th>教师</th><th>文件</th><th>状态</th><th>完成时间</th><th>操作</th></tr></thead>
        <tbody id="recent-body"></tbody>
      </table>
    </div>
  </details>
</section>
"""

_REVIEW_INDEX_HTML = """
<div class="section-head" id="teachers">
  <h2>教师审核列表</h2>
  <span class="hint" id="teacher-hint">加载中…</span>
</div>
<div class="table-wrap">
  <table>
    <thead><tr><th>教师</th><th>状态</th><th>论文</th><th>更新时间</th><th>产物</th><th>操作</th></tr></thead>
    <tbody id="teacher-body"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
  </table>
</div>
"""

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/favicon.svg?v=20261204b" type="image/svg+xml">
<link rel="icon" href="/favicon.ico?v=20261204b" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=20261204b">
<link rel="manifest" href="/site.webmanifest?v=20261204b">
<meta name="theme-color" content="#0b0b0c">
<meta name="csrf-token" content="__CSRF__">
<title>__PAGE_TITLE__ · Check-Mentor</title>
<style>__CSS__</style>
</head>
<body data-auth-mode="__AUTH_MODE__" data-reviewer="__IS_REVIEWER__" data-admin="__IS_ADMIN__" data-editor="__IS_EDITOR__" data-page="__PAGE__">
<header class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="/">
      <img class="brand-mark" src="/assets/logo-mark.svg?v=20261204b" alt="" width="38" height="38">
      <span class="brand-text"><b>Check-Mentor</b><small>学术画像与导师主页</small></span>
    </a>
    <nav class="main-nav" aria-label="主导航">__NAV__</nav>
    __ACCOUNT_BLOCK__
  </div>
</header>
<header class="page-head">
  <div class="page-head-inner">
    <p class="eyebrow">__EYEBROW__</p>
    <h1>__PAGE_TITLE__</h1>
    <p class="lede">__PAGE_LEDE__</p>
  </div>
</header>
<main class="main">
__PAGE_CONTENT__
</main>
<footer class="site-foot">
  <div class="site-foot-inner">
    <span>Check-Mentor · 学术画像与导师主页</span>
    <span>开源地址：<a href="__GITHUB_URL__" target="_blank" rel="noopener">GitHub · Srusru6/Check-Mentor-finnal</a></span>
  </div>
</footer>
<script nonce="__NONCE__">

(function () {
  const $ = (id) => document.getElementById(id);
  const form = $('upload-form');
  const fileInput = $('files');
  const drop = $('drop');
  const fileLabel = $('file-label');
  const tokenInput = $('token');
  const submitBtn = $('submit-btn');
  const modeSelect = $('mode');
  const teacherInput = $('teacher');
  const teacherField = $('teacher-field');
  const modeHint = $('mode-hint');
  const AUTH_MODE = document.body.dataset.authMode || 'off';
  const IS_REVIEWER = document.body.dataset.reviewer === '1';
  const IS_ADMIN = document.body.dataset.admin === '1';
  const IS_EDITOR = document.body.dataset.editor === '1';
  const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const queryToken = new URLSearchParams(location.search).get('token');
  if (queryToken) sessionStorage.setItem('cm_token', queryToken);

  if (tokenInput) tokenInput.value = sessionStorage.getItem('cm_token') || '';

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }
  function authHeaders() {
    if (AUTH_MODE === 'token' && tokenInput) {
      const token = tokenInput.value.trim();
      return token ? { 'Authorization': 'Bearer ' + token } : {};
    }
    return {};
  }
  function csrfHeaders(method) {
    const verb = (method || 'GET').toUpperCase();
    if (AUTH_MODE === 'session' && verb !== 'GET' && verb !== 'HEAD') {
      return { 'X-CSRF-Token': CSRF };
    }
    return {};
  }
  function withToken(url) {
    if (AUTH_MODE !== 'token' || !tokenInput) return url;
    const token = tokenInput.value.trim();
    if (!token) return url;
    return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(token);
  }
  async function api(path, options) {
    const opts = Object.assign({}, options || {});
    const method = (opts.method || 'GET').toUpperCase();
    opts.headers = Object.assign({}, opts.headers || {}, authHeaders(), csrfHeaders(method));
    const res = await fetch(path, opts);
    if (res.status === 401) {
      if (AUTH_MODE === 'session') {
        location.href = '/login?next=' + encodeURIComponent(location.pathname);
        throw new Error('登录已过期，正在跳转登录页');
      }
      throw new Error('需要有效的访问令牌，请填写后重试');
    }
    if (res.status === 403) {
      throw new Error('会话校验失败，请刷新页面后重试');
    }
    if (!res.ok) {
      let detail = '请求失败（HTTP ' + res.status + '）';
      try {
        const data = await res.json();
        if (data && data.detail) {
          detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
        }
      } catch (err) { /* keep default */ }
      throw new Error(detail);
    }
    return res.json();
  }
  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    return isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', {
      timeZone: 'Asia/Shanghai', hour12: false,
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit'
    });
  }
  function selectedFiles() {
    return fileInput ? Array.from(fileInput.files || []) : [];
  }
  function updateFileLabel() {
    if (!fileLabel || !modeSelect || !fileInput) return;
    const files = selectedFiles();
    const batch = modeSelect.value === 'batch';
    if (!files.length) {
      fileLabel.textContent = batch
        ? '可一次选择多个 ZIP / PDF 提交包'
        : 'PDF / ZIP / MD / TXT / JSON / DOCX';
      return;
    }
    const total = files.reduce((sum, f) => sum + f.size, 0);
    fileLabel.textContent = files.map((f) => f.name).join('、') + '（' + (total / 1048576).toFixed(1) + ' MB）';
  }

  function applyMode() {
    if (!modeSelect || !teacherInput || !teacherField || !submitBtn || !modeHint) return;
    const batch = modeSelect.value === 'batch';
    teacherInput.disabled = batch;
    teacherField.classList.toggle('disabled', batch);
    submitBtn.textContent = batch ? '批量加入队列' : '开始生成';
    modeHint.textContent = batch
      ? '批量模式：每个文件作为一份独立提交包，各自推导教师姓名并单独排队；提交后可在此页查看队列。'
      : '单个模式：同一教师的多个文件会合并为一份提交，多文件时必须填写教师姓名。';
    updateFileLabel();
  }
  if (modeSelect) modeSelect.addEventListener('change', applyMode);

  if (drop && fileInput) {
    drop.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', updateFileLabel);
    ['dragenter', 'dragover'].forEach((name) => drop.addEventListener(name, (e) => {
      e.preventDefault(); drop.classList.add('drag');
    }));
    ['dragleave', 'drop'].forEach((name) => drop.addEventListener(name, (e) => {
      e.preventDefault(); drop.classList.remove('drag');
    }));
    drop.addEventListener('drop', (e) => {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        fileInput.files = e.dataTransfer.files;
        updateFileLabel();
      }
    });
  }

  const saveToken = $('save-token');
  if (saveToken && tokenInput) {
    saveToken.addEventListener('click', () => {
      sessionStorage.setItem('cm_token', tokenInput.value.trim());
      $('form-hint').textContent = 'Token 已保存';
      loadTeachers();
    });
  }

  const statusLabels = { queued: '排队中', running: '生成中', success: '已完成', failed: '失败' };
  function statusPill(status) {
    return '<span class="pill ' + esc(status) + '">' + esc(statusLabels[status] || status) + '</span>';
  }
  function jobActions(job) {
    if (job.status !== 'success') return '<span class="muted">—</span>';
    const links = [];
    if (job.kind === 'homepage' && job.homepage_url) {
      return '<a class="btn small" href="' + esc(withToken(job.homepage_url)) + '" target="_blank" rel="noopener">主页</a>';
    }
    if (job.review_url) links.push('<a class="btn small" href="' + esc(withToken(job.review_url)) + '">审核</a>');
    if (job.homepage_url) links.push('<a class="btn ghost small" href="' + esc(withToken(job.homepage_url)) + '" target="_blank" rel="noopener">主页</a>');
    if (job.dashboard_url) links.push('<a class="btn ghost small" href="' + esc(withToken(job.dashboard_url)) + '" target="_blank" rel="noopener">数据看板</a>');
    if (job.report_url) links.push('<a class="btn ghost small" href="' + esc(withToken(job.report_url)) + '" target="_blank" rel="noopener">报告</a>');
    if (job.download_url) links.push('<a class="btn ghost small" href="' + esc(withToken(job.download_url)) + '">下载</a>');
    return links.join('');
  }

  let activeCount = 0;
  let queueBusy = false;
  function renderQueue(data) {
    if (!$('queue-body')) return;
    const counts = data.counts || {};
    $('q-running').textContent = counts.running || 0;
    $('q-queued').textContent = counts.queued || 0;
    $('q-success').textContent = counts.success || 0;
    $('q-failed').textContent = counts.failed || 0;
    $('q-workers').textContent = '工作线程 ' + (data.workers || 1);
    const active = (data.running || []).concat(data.queued || []);
    const rows = active.map((job) => {
      let position = '—';
      if (job.status === 'running') position = '<span class="queue-pos">处理中</span>';
      else if (job.queue_position) position = '<span class="queue-pos">#' + Number(job.queue_position) + '</span>';
      const teacher = job.teacher
        ? '<span class="teacher">' + esc(job.teacher) + '</span>'
        : '<span class="muted">待推导</span>';
      const error = job.status === 'failed'
        ? '<div class="queue-error">' + esc(job.error || '') + '</div>' : '';
      return '<tr>'
        + '<td>' + position + '</td>'
        + '<td>' + teacher + '</td>'
        + '<td class="queue-file">' + esc(job.filename || '—') + '</td>'
        + '<td>' + statusPill(job.status) + error + '</td>'
        + '<td class="muted">' + esc(formatTime(job.created_at)) + '</td>'
        + '<td>' + jobActions(job) + '</td>'
        + '</tr>';
    });
    $('queue-body').innerHTML = rows.length
      ? rows.join('')
      : '<tr><td colspan="6" class="empty">队列为空。上传提交包后会在这里显示排队顺序。</td></tr>';
    const recent = data.recent || [];
    $('recent-wrap').hidden = recent.length === 0;
    $('recent-count').textContent = recent.length;
    $('recent-body').innerHTML = recent.map((job) => {
      const teacher = job.teacher
        ? '<span class="teacher">' + esc(job.teacher) + '</span>'
        : '<span class="muted">—</span>';
      const error = job.status === 'failed'
        ? '<div class="queue-error">' + esc(job.error || '') + '</div>' : '';
      return '<tr>'
        + '<td>' + teacher + '</td>'
        + '<td class="queue-file">' + esc(job.filename || '—') + '</td>'
        + '<td>' + statusPill(job.status) + error + '</td>'
        + '<td class="muted">' + esc(formatTime(job.finished_at || job.updated_at)) + '</td>'
        + '<td>' + jobActions(job) + '</td>'
        + '</tr>';
    }).join('');
    if (activeCount > 0 && active.length < activeCount) {
      loadTeachers();
      loadPendingChanges();
    }
    activeCount = active.length;
    $('queue-hint').textContent = active.length
      ? ('当前 ' + active.length + ' 个任务在处理队列中 · 每 2 秒自动刷新')
      : '队列空闲 · 每 2 秒自动刷新';
  }

  async function loadQueue() {
    if (queueBusy || !$('queue-body')) return;
    queueBusy = true;
    try {
      renderQueue(await api('/api/queue'));
    } catch (err) {
      $('queue-hint').textContent = err.message;
    } finally {
      queueBusy = false;
    }
  }

  async function loadPendingChanges() {
    if (IS_REVIEWER || !IS_ADMIN) return;
    if (!$('pending-wrap') || !$('pending-head') || !$('pending-body')) return;
    try {
      const data = await api('/api/reviews/changes?status=pending&limit=20');
      const changes = data.changes || [];
      $('pending-head').hidden = changes.length === 0;
      $('pending-wrap').hidden = changes.length === 0;
      $('pending-hint').textContent = changes.length
        ? ('共 ' + changes.length + ' 条待审核') : '';
      $('pending-body').innerHTML = changes.map((change) => {
        const modeLabel = change.mode === 'replace' ? '替换原文' : '追加末尾';
        const raw = String(change.new_text || '').replace(/\\s+/g, ' ');
        const excerpt = raw.slice(0, 90) + (raw.length > 90 ? '…' : '');
        const link = withToken('/review/' + encodeURIComponent(change.teacher)) + '#changes';
        return '<tr>'
          + '<td class="teacher">' + esc(change.teacher) + '</td>'
          + '<td>' + esc(change.author || '审核员') + '</td>'
          + '<td>' + esc(modeLabel) + '</td>'
          + '<td class="muted">' + esc(excerpt) + '</td>'
          + '<td class="muted">' + esc(formatTime(change.created_at)) + '</td>'
          + '<td><a class="btn small" href="' + esc(link) + '">去审核</a></td>'
          + '</tr>';
      }).join('');
    } catch (err) {
      $('pending-head').hidden = true;
      $('pending-wrap').hidden = true;
    }
  }

  if (form && modeSelect && submitBtn) {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!selectedFiles().length) {
        $('form-hint').textContent = '请先选择文件';
        return;
      }
      const batch = modeSelect.value === 'batch';
      submitBtn.disabled = true;
      $('form-hint').textContent = batch
        ? ('正在上传 ' + selectedFiles().length + ' 个文件…')
        : '正在上传…';
      try {
        if (batch) {
          const data = await api('/api/analyze/batch', {
            method: 'POST', body: new FormData(form)
          });
          $('form-hint').textContent = '已提交 ' + data.count + ' 个任务，正在排队';
        } else {
          await api('/api/analyze', { method: 'POST', body: new FormData(form) });
          $('form-hint').textContent = '已提交，正在排队';
        }
        form.reset();
        applyMode();
        await loadQueue();
        loadPendingChanges();
      } catch (err) {
        $('form-hint').textContent = err.message;
      } finally {
        submitBtn.disabled = false;
      }
    });
  }

  let lastTeachersPayload = { teachers: [] };
  let activeDepartment = '';
  let activeApproval = '';
  let activeHomeView = 'map';
  let starmapBound = false;
  let starmapSceneSignature = null;
  let starmapNodes = new Map();
  let starmapEntities = new Map();
  let starmapTeachers = new Map();
  let starmapSelected = '';
  let starmapCanvas = null;
  let starmapCtx = null;
  let starmapDpr = 1;
  let starmapWidth = 0;
  let starmapHeight = 0;
  let starmapFit = 1;
  let starmapCamera = { x: 0, y: 0, k: 1 };
  let starmapHomeCamera = { x: 0, y: 0, k: 1 };
  let starmapCameraTween = null;
  let starmapCameraReady = false;
  let starmapLinks = [];
  let starmapPointer = { x: 0, y: 0, active: false };
  let starmapHovered = '';
  let starmapDrag = null;
  let starmapSuppressClick = 0;
  let starmapRaf = 0;
  let starmapMesh = [];
  let starmapDust = [];
  let starmapRipples = [];
  let starmapLastRipple = 0;
  let starmapLastPointer = { x: 0, y: 0 };
  let starmapVisibleNames = new Set();
  let starmapVisibleDepts = new Set();
  let starmapMeshCols = 15;
  let starmapMeshRows = 10;

  const DEPT_COLORS = ['#8a5a2b', '#2f7d6b', '#2f5d9f', '#9a4d5a', '#63528f', '#5f7a3a', '#7a5a44'];
  const WEAK_AREAS = new Set([
    '研究工作', '研究', '科研工作', '研究方向', '学术研究', '主要研究',
    '其他', '暂无', '未分类', 'research', 'research work', 'research direction',
    'research directions', 'general', 'other', 'n/a', 'none'
  ]);

  function departmentColor(name) {
    const text = String(name || '');
    let hash = 0;
    for (let i = 0; i < text.length; i += 1) {
      hash = ((hash * 31) + text.charCodeAt(i)) >>> 0;
    }
    return DEPT_COLORS[hash % DEPT_COLORS.length];
  }

  function departmentOf(teacher) {
    return String(teacher.department || '未分类').trim() || '未分类';
  }

  function cleanAreas(teacher) {
    return (teacher.research_areas || [])
      .map((area) => String(area || '').trim())
      .filter((area) => area.length >= 2 && !WEAK_AREAS.has(area.toLowerCase()))
      .slice(0, 3);
  }

  function displayTagline(teacher) {
    const department = departmentOf(teacher);
    const raw = String(teacher.tagline || '').trim();
    if (!raw || raw === department || raw === String(teacher.affiliation || '').trim()) {
      return teacher.has_homepage
        ? '研究方向与代表性成果正在整理，进入主页查看完整介绍。'
        : '尚未生成 AI 主页，点击“查看主页”查看规则回退版本。';
    }
    return raw;
  }

  const STAR_DEPT_COLORS = [
    '#7fb3ea', '#f5c75c', '#8fd6b4', '#c4a7f5', '#f4a7b9', '#f0b36b', '#72d4d9'
  ];
  const STAR_WORLD = { w: 1200, h: 780, cx: 600, cy: 390 };
  function starTeacherKey(name) { return 'teacher:' + String(name || ''); }
  function starDeptKey(name) { return 'dept:' + String(name || ''); }
  function starColorFor(name) {
    let hash = 0;
    const text = String(name || '');
    for (let index = 0; index < text.length; index += 1) {
      hash = ((hash * 31) + text.charCodeAt(index)) >>> 0;
    }
    return STAR_DEPT_COLORS[hash % STAR_DEPT_COLORS.length];
  }
  function starClamp(value, low, high) {
    return Math.max(low, Math.min(high, value));
  }
  function starEase(value) {
    return 1 - Math.pow(1 - value, 3);
  }
  function starFont(size, weight) {
    return String(weight || 600) + ' ' + size.toFixed(1)
      + 'px "Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif';
  }
  function starSerifFont(size, weight) {
    return String(weight || 600) + ' ' + size.toFixed(1)
      + 'px "Noto Serif SC","Songti SC","STSong",Georgia,serif';
  }
  function starRoundRect(ctx, x, y, width, height, radius) {
    const r = Math.min(radius, height / 2, width / 2);
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + width, y, x + width, y + height, r);
    ctx.arcTo(x + width, y + height, x, y + height, r);
    ctx.arcTo(x, y + height, x, y, r);
    ctx.arcTo(x, y, x + width, y, r);
    ctx.closePath();
  }
  function starIsVisible(entity) {
    if (!entity) return false;
    if (entity.type === 'root') return true;
    if (entity.type === 'dept') return starmapVisibleDepts.has(entity.name);
    return starmapVisibleNames.has(entity.name);
  }
  function buildStarMap(teachers) {
    starmapTeachers = new Map();
    starmapNodes = new Map();
    starmapEntities = new Map();
    starmapLinks = [];
    teachers.forEach((teacher) => {
      starmapTeachers.set(String(teacher.name || ''), teacher);
    });
    let seed = 20261204;
    const random = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    const addEntity = (entity) => {
      entity.phase = random() * Math.PI * 2;
      entity.proximity = 0;
      entity.sx = 0;
      entity.sy = 0;
      starmapNodes.set(entity.key, entity);
      starmapEntities.set(entity.key, entity);
    };

    addEntity({
      key: 'root', type: 'root', name: '北京大学物理学院', dept: '',
      x: STAR_WORLD.cx, y: STAR_WORLD.cy, baseRadius: 46,
      color: '#f4d27c', ampX: 1.1, ampY: 1.0,
    });

    const grouped = new Map();
    teachers.forEach((teacher) => {
      const dept = departmentOf(teacher);
      if (!grouped.has(dept)) grouped.set(dept, []);
      grouped.get(dept).push(teacher);
    });
    const deptNames = Array.from(grouped.keys()).sort((a, b) => {
      const countDiff = grouped.get(b).length - grouped.get(a).length;
      return countDiff || a.localeCompare(b, 'zh-Hans-CN');
    });
    const departmentLayouts = deptNames.map((dept, index) => {
      const angle = deptNames.length
        ? (-Math.PI / 2) + index * 2 * Math.PI / deptNames.length
        : 0;
      const x = STAR_WORLD.cx + Math.cos(angle) * 330;
      const y = STAR_WORLD.cy + Math.sin(angle) * 195;
      const list = grouped.get(dept).slice().sort((a, b) => {
        return String(a.name || a.display_name || '').localeCompare(
          String(b.name || b.display_name || ''), 'zh-Hans-CN'
        );
      });
      const stars = list.map((teacher, starIndex) => {
        const perRing = 5;
        const ring = Math.floor(starIndex / perRing);
        const ringIndex = starIndex % perRing;
        const ringCount = Math.min(perRing, list.length - ring * perRing);
        const spread = Math.min(1.5, 0.58 + ringCount * 0.16);
        const offset = ringCount <= 1
          ? 0
          : (ringIndex - (ringCount - 1) / 2) * (spread / (ringCount - 1));
        const distance = 104 + (ringIndex % 2) * 44 + ring * 62;
        const starAngle = angle + offset;
        return {
          teacher: teacher,
          x: x + Math.cos(starAngle) * distance,
          y: y + Math.sin(starAngle) * distance * 0.82,
        };
      });
      return {
        dept: dept, x: x, y: y, count: list.length, stars: stars,
        color: starColorFor(dept),
      };
    });

    departmentLayouts.forEach((layout, index) => {
      const deptKey = starDeptKey(layout.dept);
      addEntity({
        key: deptKey, type: 'dept', name: layout.dept, dept: layout.dept,
        x: layout.x, y: layout.y, baseRadius: 22, count: layout.count,
        color: layout.color, ampX: 2.0, ampY: 1.8,
      });
      starmapLinks.push({
        from: 'root', to: deptKey, kind: 'root',
        color: layout.color, phase: random() * Math.PI * 2,
      });
      layout.stars.forEach((star) => {
        const teacher = star.teacher;
        const name = String(teacher.name || '');
        const key = starTeacherKey(name);
        const approved = !!teacher.approved;
        addEntity({
          key: key, type: 'teacher', name: name, dept: layout.dept,
          teacher: teacher, x: star.x, y: star.y, baseRadius: 6.1,
          color: approved ? '#ffd166' : layout.color, approved: approved,
          ampX: 3.2 + random() * 2.2, ampY: 3.8 + random() * 2.8,
        });
        starmapLinks.push({
          from: deptKey, to: key, kind: 'teacher',
          color: layout.color, phase: random() * Math.PI * 2,
        });
      });
      const next = departmentLayouts[(index + 1) % departmentLayouts.length];
      if (next && next !== layout) {
        starmapLinks.push({
          from: deptKey, to: starDeptKey(next.dept), kind: 'ring',
          color: '#6f9cc9', phase: random() * Math.PI * 2,
        });
      }
      layout.stars.forEach((star, starIndex) => {
        const nextStar = layout.stars[starIndex + 1];
        if (!nextStar) return;
        starmapLinks.push({
          from: starTeacherKey(star.teacher.name),
          to: starTeacherKey(nextStar.teacher.name),
          kind: 'peer', color: layout.color,
          phase: random() * Math.PI * 2,
        });
      });
    });

    starmapMeshCols = 15;
    starmapMeshRows = 10;
    starmapMesh = [];
    for (let row = 0; row < starmapMeshRows; row += 1) {
      const points = [];
      for (let col = 0; col < starmapMeshCols; col += 1) {
        points.push({
          x: 18 + col * (STAR_WORLD.w - 36) / (starmapMeshCols - 1)
            + (random() - 0.5) * 24,
          y: 8 + row * (STAR_WORLD.h - 16) / (starmapMeshRows - 1)
            + (random() - 0.5) * 20,
          phase: random() * Math.PI * 2,
          amp: 4 + random() * 5,
          depth: 0.45 + random() * 0.55,
          sx: 0, sy: 0,
        });
      }
      starmapMesh.push(points);
    }
    starmapDust = [];
    for (let index = 0; index < 65; index += 1) {
      starmapDust.push({
        x: random() * STAR_WORLD.w,
        y: random() * STAR_WORLD.h,
        size: 0.5 + random() * 1.25,
        phase: random() * Math.PI * 2,
      });
    }
    const loading = $('starmap-loading');
    if (loading) loading.hidden = true;
  }
  function renderStarMap(teachers, visibleTeachers) {
    if (!$('home-starmap-canvas')) return;
    initStarMap();
    const signature = teachers.map((teacher) => [
      teacher.name, teacher.display_name, teacher.department,
      teacher.approved ? '1' : '0', teacher.papers,
      (teacher.research_areas || []).join(',')
    ].join('~')).join('|');
    if (signature !== starmapSceneSignature) {
      buildStarMap(teachers);
      starmapSceneSignature = signature;
      if (starmapSelected && starmapEntities.has(starmapSelected)) {
        renderStarDetail(starmapSelected);
      } else if (starmapSelected) {
        clearStarSelection();
      }
    }
    applyStarFilter(visibleTeachers || []);
  }
  function applyStarFilter(visibleTeachers) {
    const teachers = Array.isArray(visibleTeachers) ? visibleTeachers : [];
    starmapVisibleNames = new Set(teachers.map((teacher) => String(teacher.name || '')));
    starmapVisibleDepts = new Set(teachers.map((teacher) => departmentOf(teacher)));
    if (starmapSelected.indexOf('teacher:') === 0) {
      const selectedName = starmapSelected.slice('teacher:'.length);
      if (!starmapVisibleNames.has(selectedName)) clearStarSelection();
    } else if (starmapSelected.indexOf('dept:') === 0) {
      const selectedDept = starmapSelected.slice('dept:'.length);
      if (!starmapVisibleDepts.has(selectedDept)) clearStarSelection();
    }
    const empty = $('starmap-empty');
    if (empty) {
      empty.hidden = starmapVisibleNames.size > 0;
      empty.textContent = starmapTeachers.size
        ? '当前筛选没有匹配的导师。'
        : '暂无导师数据。';
    }
  }
  function syncGalleryInsets() {
    const topbar = document.querySelector('.topbar');
    const topbarHeight = topbar
      ? topbar.getBoundingClientRect().height : 64;
    const compact = window.innerWidth <= 900;
    const titleTop = Math.round(topbarHeight + (compact ? 12 : 22));
    const statsTop = titleTop + (compact ? 62 : 117);
    const hintTop = statsTop + (compact ? 50 : 60);
    const root = document.documentElement;
    root.style.setProperty('--gallery-title-top', titleTop + 'px');
    root.style.setProperty('--gallery-stats-top', statsTop + 'px');
    root.style.setProperty('--gallery-hint-top', hintTop + 'px');
  }
  function starHomeCamera() {
    const fit = Math.min(
      starmapWidth / STAR_WORLD.w, starmapHeight / STAR_WORLD.h
    );
    const k = fit * 0.92;
    return {
      x: starmapWidth / 2 - STAR_WORLD.cx * k,
      y: starmapHeight * 0.48 - STAR_WORLD.cy * k,
      k: k,
    };
  }
  function updateStarZoomLabel() {
    const label = $('starmap-zoom-label');
    if (!label) return;
    const fit = starmapFit || 1;
    label.textContent = Math.round(starmapCamera.k / fit * 100) + '%';
  }
  function resizeStarCanvas(resetCamera) {
    const stage = $('starmap-stage');
    if (!starmapCanvas || !stage) return;
    const rect = stage.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
    const firstSize = starmapWidth === 0;
    starmapWidth = rect.width;
    starmapHeight = rect.height;
    starmapDpr = Math.min(2, window.devicePixelRatio || 1);
    starmapCanvas.width = Math.round(starmapWidth * starmapDpr);
    starmapCanvas.height = Math.round(starmapHeight * starmapDpr);
    starmapCanvas.style.width = starmapWidth + 'px';
    starmapCanvas.style.height = starmapHeight + 'px';
    starmapFit = Math.min(
      starmapWidth / STAR_WORLD.w, starmapHeight / STAR_WORLD.h
    ) || 1;
    starmapHomeCamera = starHomeCamera();
    if (resetCamera || firstSize || !starmapCameraReady) {
      starmapCamera = Object.assign({}, starmapHomeCamera);
      starmapCameraReady = true;
    }
    updateStarZoomLabel();
  }
  function starCanvasPoint(event) {
    if (!starmapCanvas) return { x: 0, y: 0 };
    const rect = starmapCanvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }
  function animateStarCamera(target, duration) {
    starmapCameraTween = {
      from: Object.assign({}, starmapCamera),
      to: Object.assign({}, target),
      started: performance.now(),
      duration: duration || 460,
    };
  }
  function focusStar(key) {
    const entity = starmapEntities.get(key);
    if (!entity) return;
    if (activeHomeView !== 'map') setHomeView('map');
    if (entity.type === 'root') {
      animateStarCamera(Object.assign({}, starmapHomeCamera));
      return;
    }
    const targetK = Math.max(
      starmapCamera.k, starmapFit * (entity.type === 'teacher' ? 1.7 : 1.28)
    );
    animateStarCamera({
      x: starmapWidth * 0.44 - entity.x * targetK,
      y: starmapHeight * 0.5 - entity.y * targetK,
      k: targetK,
    });
  }
  function zoomStarAt(point, factor) {
    starmapCameraTween = null;
    const minScale = starmapFit * 0.62;
    const maxScale = starmapFit * 4.4;
    const nextScale = starClamp(starmapCamera.k * factor, minScale, maxScale);
    const ratio = nextScale / starmapCamera.k;
    starmapCamera.x = point.x - (point.x - starmapCamera.x) * ratio;
    starmapCamera.y = point.y - (point.y - starmapCamera.y) * ratio;
    starmapCamera.k = nextScale;
    updateStarZoomLabel();
  }
  function findStarNodeAt(x, y) {
    let found = null;
    let foundDistance = Infinity;
    const zoomBoost = Math.max(
      0.9, Math.min(2.3, starmapCamera.k / Math.max(starmapFit, 0.001))
    );
    starmapEntities.forEach((entity) => {
      if (!starIsVisible(entity)) return;
      const radius = (entity.type === 'root' ? 46 : entity.type === 'dept' ? 27 : 20)
        * zoomBoost;
      const distance = Math.hypot(entity.sx - x, entity.sy - y);
      if (distance < radius && distance < foundDistance) {
        found = entity;
        foundDistance = distance;
      }
    });
    return found;
  }
  function starTooltipHtml(entity) {
    if (entity.type === 'teacher') {
      const teacher = entity.teacher || {};
      return '<b>' + esc(teacher.display_name || teacher.name || entity.name) + '</b>'
        + '<span class="muted">' + esc(entity.dept) + ' · '
        + (teacher.approved ? '已通过' : '未通过') + '</span>';
    }
    if (entity.type === 'dept') {
      return '<b>' + esc(entity.name) + '</b>'
        + '<span class="muted">分中心 · ' + entity.count + ' 位导师</span>';
    }
    return '<b>北京大学物理学院</b><span class="muted">总中心</span>';
  }
  function starTooltipPosition(x, y) {
    const tooltip = $('starmap-tooltip');
    if (!tooltip) return;
    tooltip.style.left = starClamp(x, 80, starmapWidth - 80) + 'px';
    tooltip.style.top = starClamp(y, 56, starmapHeight - 24) + 'px';
  }
  function setStarHovered(key, x, y) {
    if (key !== starmapHovered) {
      starmapHovered = key;
      const tooltip = $('starmap-tooltip');
      if (key) {
        const entity = starmapEntities.get(key);
        if (tooltip && entity) {
          tooltip.innerHTML = starTooltipHtml(entity);
          tooltip.hidden = false;
        }
      } else if (tooltip) {
        tooltip.hidden = true;
      }
      if (starmapCanvas) {
        starmapCanvas.classList.toggle('is-hovering', !!key);
      }
    }
    if (key) starTooltipPosition(x, y);
  }
  function hideStarTooltip() {
    starmapHovered = '';
    const tooltip = $('starmap-tooltip');
    if (tooltip) tooltip.hidden = true;
    if (starmapCanvas) starmapCanvas.classList.remove('is-hovering');
  }
  function teacherForStar(entity) {
    if (!entity) return null;
    return entity.teacher || starmapTeachers.get(String(entity.name || ''));
  }
  function renderStarDetail(key) {
    const detail = $('starmap-detail');
    const entity = starmapEntities.get(key);
    if (!detail || !entity) return;
    let html = '<button class="starmap-close" type="button" data-detail-close aria-label="关闭">×</button>';
    if (entity.type === 'teacher') {
      const teacher = teacherForStar(entity);
      if (!teacher) return;
      const approved = !!teacher.approved;
      const areas = cleanAreas(teacher)
        .map((area) => '<span class="starmap-tag">' + esc(area) + '</span>').join('');
      const actions = [];
      actions.push('<a class="btn small" href="' + esc(withToken(teacher.homepage_url)) + '" target="_blank" rel="noopener">进入主页</a>');
      if (teacher.has_report) {
        actions.push('<a class="btn ghost small" href="' + esc(withToken(teacher.report_url)) + '" target="_blank" rel="noopener">官方报告</a>');
      }
      if (IS_REVIEWER) {
        actions.push('<a class="btn ghost small" href="' + esc(withToken(teacher.review_url)) + '">审核对比</a>');
      } else if (IS_EDITOR || IS_ADMIN) {
        actions.push('<a class="btn ghost small" href="/report/' + encodeURIComponent(teacher.name) + '/edit">编辑报告</a>');
      }
      if (teacher.has_dashboard) {
        actions.push('<a class="btn ghost small" href="' + esc(withToken(teacher.dashboard_url)) + '" target="_blank" rel="noopener">数据看板</a>');
      }
      html += '<h4>' + esc(teacher.display_name || teacher.name) + '</h4>'
        + '<div class="starmap-detail-sub">' + esc(entity.dept) + '</div>'
        + '<span class="starmap-status ' + (approved ? 'ok' : 'no') + '">'
        + (approved ? '已通过' : '未通过') + '</span>'
        + '<div class="starmap-detail-tags">' + (areas || '<span class="starmap-tag">研究方向待整理</span>') + '</div>'
        + '<div class="starmap-detail-sub">' + Number(teacher.papers || 0) + ' 篇论文 · 双击星点可直接进入主页</div>'
        + '<div class="starmap-detail-actions">' + actions.join('') + '</div>';
    } else if (entity.type === 'dept') {
      const list = Array.from(starmapTeachers.values())
        .filter((teacher) => departmentOf(teacher) === entity.name)
        .sort((a, b) => String(a.name || a.display_name || '').localeCompare(
          String(b.name || b.display_name || ''), 'zh-Hans-CN'
        ));
      const links = list.map((teacher) => (
        '<button class="starmap-dept-link" type="button" data-star-teacher="'
        + esc(teacher.name) + '"><span>' + esc(teacher.display_name || teacher.name)
        + '</span><span>' + (teacher.approved ? '已通过' : '未通过') + '</span></button>'
      )).join('');
      html += '<h4>' + esc(entity.name) + '</h4>'
        + '<div class="starmap-detail-sub">分中心 · ' + list.length + ' 位导师</div>'
        + '<div class="starmap-detail-actions"><button class="btn ghost small" type="button" data-star-dept-filter="'
        + esc(entity.name) + '">仅显示该系所</button></div>'
        + '<div class="starmap-dept-list">' + (links || '<span class="starmap-detail-sub">暂无导师</span>') + '</div>';
    } else {
      const approvedTotal = Array.from(starmapTeachers.values())
        .filter((teacher) => teacher.approved).length;
      html += '<h4>北京大学物理学院</h4>'
        + '<div class="starmap-detail-sub">总中心 · 连接所有系所与导师</div>'
        + '<div class="starmap-detail-sub" style="margin-top:8px">'
        + starmapTeachers.size + ' 位导师 · ' + approvedTotal
        + ' 位已通过<br>滚轮缩放 · 拖拽平移 · 单击选择并聚焦</div>';
    }
    detail.innerHTML = html;
    detail.hidden = false;
  }
  function selectStarKey(key, focus) {
    const entity = starmapEntities.get(key);
    if (!entity) return;
    starmapSelected = key;
    renderStarDetail(key);
    if (focus) focusStar(key);
  }
  function clearStarSelection() {
    starmapSelected = '';
    const detail = $('starmap-detail');
    if (detail) detail.hidden = true;
  }
  function setHomeView(view) {
    activeHomeView = view === 'cards' ? 'cards' : 'map';
    document.body.dataset.galleryView = activeHomeView;
    const mapPanel = $('home-map-panel');
    const grid = $('home-grid');
    if (mapPanel) mapPanel.hidden = activeHomeView !== 'map';
    if (grid) grid.hidden = activeHomeView !== 'cards';
    document.querySelectorAll('[data-home-view]').forEach((button) => {
      button.setAttribute(
        'aria-pressed', button.dataset.homeView === activeHomeView ? 'true' : 'false'
      );
    });
    if (activeHomeView === 'map') {
      requestAnimationFrame(() => {
        resizeStarCanvas(false);
        startStarMapLoop();
      });
    } else {
      stopStarMapLoop();
      hideStarTooltip();
    }
  }
  function startStarMapLoop() {
    if (starmapRaf) return;
    starmapRaf = requestAnimationFrame(starLoop);
  }
  function stopStarMapLoop() {
    if (starmapRaf) cancelAnimationFrame(starmapRaf);
    starmapRaf = 0;
  }
  function starLoop(now) {
    starmapRaf = 0;
    if (activeHomeView !== 'map' || !starmapCtx) return;
    drawStarFrame(now || performance.now());
    starmapRaf = requestAnimationFrame(starLoop);
  }
  function drawStarFrame(now) {
    const ctx = starmapCtx;
    if (!ctx) return;
    if (starmapCameraTween) {
      const tween = starmapCameraTween;
      const progress = Math.min(
        1, (now - tween.started) / Math.max(1, tween.duration)
      );
      const eased = starEase(progress);
      starmapCamera = {
        x: tween.from.x + (tween.to.x - tween.from.x) * eased,
        y: tween.from.y + (tween.to.y - tween.from.y) * eased,
        k: tween.from.k + (tween.to.k - tween.from.k) * eased,
      };
      if (progress >= 1) starmapCameraTween = null;
      updateStarZoomLabel();
    }
    ctx.setTransform(starmapDpr, 0, 0, starmapDpr, 0, 0);
    ctx.clearRect(0, 0, starmapWidth, starmapHeight);
    const t = now || performance.now();
    starmapEntities.forEach((entity) => {
      const waveX = Math.sin(t * 0.00055 + entity.phase) * entity.ampX;
      const waveY = Math.cos(t * 0.0007 + entity.phase * 1.17) * entity.ampY;
      entity.sx = (entity.x + waveX) * starmapCamera.k + starmapCamera.x;
      entity.sy = (entity.y + waveY) * starmapCamera.k + starmapCamera.y;
      entity.proximity = 0;
      if (starmapPointer.active) {
        const distance = Math.hypot(
          entity.sx - starmapPointer.x, entity.sy - starmapPointer.y
        );
        entity.proximity = Math.max(0, 1 - distance / 118);
      }
    });
    if (starmapPointer.active && !starmapDrag) {
      const hovered = findStarNodeAt(starmapPointer.x, starmapPointer.y);
      setStarHovered(
        hovered ? hovered.key : '', starmapPointer.x, starmapPointer.y
      );
    }
    drawStarAmbient(ctx, t);
    drawStarMesh(ctx, t);
    drawStarLinks(ctx, t);
    drawStarNodes(ctx, t);
    drawStarLens(ctx, t);
  }
  function drawStarAmbient(ctx, now) {
    const root = starmapEntities.get('root');
    if (root && root.sx) {
      const radius = Math.max(170, 220 * Math.min(1.8, starmapCamera.k));
      const glow = ctx.createRadialGradient(
        root.sx, root.sy, 0, root.sx, root.sy, radius
      );
      glow.addColorStop(0, 'rgba(238,195,102,.13)');
      glow.addColorStop(0.34, 'rgba(85,134,188,.07)');
      glow.addColorStop(1, 'rgba(3,9,17,0)');
      ctx.fillStyle = glow;
      ctx.fillRect(root.sx - radius, root.sy - radius, radius * 2, radius * 2);
    }
    if (starmapPointer.active) {
      const pointerGlow = ctx.createRadialGradient(
        starmapPointer.x, starmapPointer.y, 0,
        starmapPointer.x, starmapPointer.y, 170
      );
      pointerGlow.addColorStop(0, 'rgba(92,190,242,.10)');
      pointerGlow.addColorStop(0.5, 'rgba(70,144,208,.045)');
      pointerGlow.addColorStop(1, 'rgba(3,9,17,0)');
      ctx.fillStyle = pointerGlow;
      ctx.fillRect(
        starmapPointer.x - 170, starmapPointer.y - 170, 340, 340
      );
    }
    ctx.save();
    ctx.strokeStyle = 'rgba(117,174,222,.08)';
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 9]);
    ctx.lineDashOffset = -now * 0.004;
    [250, 342].forEach((radius) => {
      ctx.beginPath();
      ctx.arc(
        STAR_WORLD.cx * starmapCamera.k + starmapCamera.x,
        STAR_WORLD.cy * starmapCamera.k + starmapCamera.y,
        radius * starmapCamera.k, 0, Math.PI * 2
      );
      ctx.stroke();
    });
    ctx.restore();

    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    const currentGradient = ctx.createLinearGradient(0, 0, starmapWidth, 0);
    currentGradient.addColorStop(0, 'rgba(55,126,184,0)');
    currentGradient.addColorStop(0.3, 'rgba(73,157,211,.05)');
    currentGradient.addColorStop(0.68, 'rgba(64,139,194,.035)');
    currentGradient.addColorStop(1, 'rgba(55,126,184,0)');
    for (let band = 0; band < 4; band += 1) {
      ctx.beginPath();
      const baseY = starmapHeight * (0.22 + band * 0.18);
      for (let x = -40; x <= starmapWidth + 40; x += 22) {
        const y = baseY
          + Math.sin(x * 0.0042 + now * 0.00032 + band * 1.7) * 24
          + Math.sin(x * 0.0016 - now * 0.00021 + band) * 14;
        if (x <= 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = currentGradient;
      ctx.lineWidth = 26 + band * 8;
      ctx.stroke();
    }
    ctx.restore();

    ctx.save();
    starmapDust.forEach((star) => {
      const sx = star.x * starmapCamera.k + starmapCamera.x;
      const sy = star.y * starmapCamera.k + starmapCamera.y;
      if (sx < -10 || sy < -10 || sx > starmapWidth + 10 || sy > starmapHeight + 10) {
        return;
      }
      const alpha = 0.12 + 0.22 * (0.5 + 0.5 * Math.sin(now * 0.001 + star.phase));
      ctx.fillStyle = 'rgba(197,222,250,' + alpha.toFixed(3) + ')';
      ctx.beginPath();
      ctx.arc(sx, sy, star.size, 0, Math.PI * 2);
      ctx.fill();
    });
    ctx.restore();
  }
  function drawStarMesh(ctx, now) {
    if (!starmapMesh.length) return;
    const pointer = starmapPointer;
    const k = starmapCamera.k;
    const lensRadius = 190;
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    for (let row = 0; row < starmapMesh.length; row += 1) {
      starmapMesh[row].forEach((point) => {
        const waveX = Math.sin(now * 0.00048 + point.phase) * point.amp;
        const waveY = Math.cos(now * 0.00062 + point.phase * 1.3) * point.amp;
        let sx = (point.x + waveX) * k + starmapCamera.x;
        let sy = (point.y + waveY) * k + starmapCamera.y;
        point.lens = 0;
        if (pointer.active) {
          const dx = sx - pointer.x;
          const dy = sy - pointer.y;
          const distance = Math.hypot(dx, dy) || 1;
          if (distance < lensRadius) {
            const strength = Math.pow(1 - distance / lensRadius, 2);
            point.lens = strength;
            sx += dx / distance * strength * 22;
            sy += dy / distance * strength * 22;
          }
        }
        point.sx = sx;
        point.sy = sy;
      });
    }
    for (let row = 0; row < starmapMesh.length; row += 1) {
      for (let col = 0; col < starmapMesh[row].length; col += 1) {
        const point = starmapMesh[row][col];
        const right = starmapMesh[row][col + 1];
        const below = starmapMesh[row + 1] ? starmapMesh[row + 1][col] : null;
        [right, below].forEach((next) => {
          if (!next) return;
          if (point.sx < -40 || point.sy < -40
            || point.sx > starmapWidth + 40 || point.sy > starmapHeight + 40) return;
          const alpha = 0.035 + 0.045 * point.depth
            + 0.055 * Math.max(point.lens || 0, next.lens || 0);
          ctx.strokeStyle = 'rgba(93,163,219,' + alpha.toFixed(3) + ')';
          ctx.lineWidth = 0.7 + 0.25 * point.depth;
          const midX = (point.sx + next.sx) / 2
            + Math.sin(now * 0.0005 + point.phase) * 2;
          const midY = (point.sy + next.sy) / 2
            + Math.cos(now * 0.00055 + point.phase) * 2;
          ctx.beginPath();
          ctx.moveTo(point.sx, point.sy);
          ctx.quadraticCurveTo(midX, midY, next.sx, next.sy);
          ctx.stroke();
        });
        if (point.sx < -5 || point.sy < -5
          || point.sx > starmapWidth + 5 || point.sy > starmapHeight + 5) return;
        const alpha = 0.12 + 0.18 * point.depth + 0.3 * (point.lens || 0);
        ctx.fillStyle = 'rgba(140,199,244,' + alpha.toFixed(3) + ')';
        ctx.beginPath();
        ctx.arc(point.sx, point.sy, 0.7 + point.depth * 0.5, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    ctx.restore();
  }
  function drawStarLinks(ctx, now) {
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    starmapLinks.forEach((link) => {
      const from = starmapEntities.get(link.from);
      const to = starmapEntities.get(link.to);
      if (!from || !to || !from.sx || !to.sx) return;
      const visible = starIsVisible(from) && starIsVisible(to);
      const alpha = visible
        ? (link.kind === 'root' ? 0.48 : link.kind === 'ring' ? 0.10 : 0.28)
        : 0.018;
      if (alpha < 0.02) return;
      const dx = to.sx - from.sx;
      const dy = to.sy - from.sy;
      const length = Math.hypot(dx, dy) || 1;
      const bend = Math.sin(now * 0.0006 + link.phase) * Math.min(24, length * 0.08);
      const controlX = (from.sx + to.sx) / 2 - dy / length * bend;
      const controlY = (from.sy + to.sy) / 2 + dx / length * bend;
      ctx.globalAlpha = alpha;
      ctx.strokeStyle = link.color;
      ctx.lineWidth = link.kind === 'root' ? 1.3 : 0.85;
      ctx.shadowColor = link.color;
      ctx.shadowBlur = link.kind === 'root' ? 9 : 5;
      ctx.beginPath();
      ctx.moveTo(from.sx, from.sy);
      ctx.quadraticCurveTo(controlX, controlY, to.sx, to.sy);
      ctx.stroke();
      if (link.kind === 'root' || link.kind === 'teacher') {
        const phase = (now * 0.00012 + link.phase) % 1;
        const oneMinus = 1 - phase;
        const pulseX = oneMinus * oneMinus * from.sx
          + 2 * oneMinus * phase * controlX + phase * phase * to.sx;
        const pulseY = oneMinus * oneMinus * from.sy
          + 2 * oneMinus * phase * controlY + phase * phase * to.sy;
        ctx.globalAlpha = alpha + 0.25;
        ctx.fillStyle = link.color;
        ctx.beginPath();
        ctx.arc(pulseX, pulseY, link.kind === 'root' ? 2.1 : 1.4, 0, Math.PI * 2);
        ctx.fill();
      }
    });
    ctx.restore();
  }
  function drawStarNodes(ctx, now) {
    const root = starmapEntities.get('root');
    if (root) drawStarRoot(ctx, root, now);
    starmapEntities.forEach((entity) => {
      if (entity.type === 'dept') drawStarDept(ctx, entity, now);
    });
    starmapEntities.forEach((entity) => {
      if (entity.type === 'teacher') drawStarTeacher(ctx, entity, now);
    });
  }
  function drawStarRoot(ctx, entity, now) {
    const r = entity.baseRadius * starmapCamera.k
      * (1 + 0.025 * Math.sin(now * 0.0012 + entity.phase));
    const pulse = 1 + 0.025 * Math.sin(now * 0.0009);
    ctx.save();
    ctx.shadowColor = 'rgba(244,202,103,.7)';
    ctx.shadowBlur = 28 * Math.min(1.8, starmapCamera.k);
    ctx.strokeStyle = 'rgba(219,179,85,.2)';
    ctx.lineWidth = 1;
    [1.55, 1.22].forEach((factor) => {
      ctx.beginPath();
      ctx.arc(entity.sx, entity.sy, r * factor * pulse, 0, Math.PI * 2);
      ctx.stroke();
    });
    ctx.setLineDash([3, 7]);
    ctx.strokeStyle = 'rgba(240,206,126,.38)';
    ctx.beginPath();
    ctx.arc(entity.sx, entity.sy, r * 1.34, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);
    const sphere = ctx.createRadialGradient(
      entity.sx - r * 0.28, entity.sy - r * 0.3, r * 0.08,
      entity.sx, entity.sy, r
    );
    sphere.addColorStop(0, '#fff9df');
    sphere.addColorStop(0.34, '#f6d477');
    sphere.addColorStop(0.78, '#b78a2d');
    sphere.addColorStop(1, '#6f4c0e');
    ctx.fillStyle = sphere;
    ctx.beginPath();
    ctx.arc(entity.sx, entity.sy, r, 0, Math.PI * 2);
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    const titleSize = starClamp(r * 0.31, 12, 25);
    ctx.font = starSerifFont(titleSize, 700);
    ctx.lineWidth = Math.max(2, titleSize * 0.14);
    ctx.strokeStyle = 'rgba(18,24,28,.72)';
    ctx.fillStyle = '#fff9e7';
    ctx.strokeText('北京大学', entity.sx, entity.sy - r * 0.26);
    ctx.fillText('北京大学', entity.sx, entity.sy - r * 0.26);
    ctx.strokeText('物理学院', entity.sx, entity.sy + r * 0.06);
    ctx.fillText('物理学院', entity.sx, entity.sy + r * 0.06);
    ctx.font = starFont(Math.max(6.5, titleSize * 0.39), 700);
    ctx.fillStyle = 'rgba(255,247,218,.7)';
    ctx.fillText('PEKING UNIVERSITY', entity.sx, entity.sy + r * 0.57);
    if (starmapSelected === 'root' || entity.proximity > 0.15) {
      ctx.strokeStyle = 'rgba(255,239,184,.9)';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(entity.sx, entity.sy, r * 1.48, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }
  function drawStarDept(ctx, entity, now) {
    const visible = starIsVisible(entity);
    const hover = starClamp(entity.proximity, 0, 1);
    const r = entity.baseRadius * starmapCamera.k * (1 + 0.38 * hover);
    ctx.save();
    ctx.globalAlpha = visible ? 1 : 0.12;
    ctx.shadowColor = entity.color;
    ctx.shadowBlur = 16 * Math.min(1.7, starmapCamera.k);
    ctx.fillStyle = 'rgba(5,17,31,.86)';
    ctx.strokeStyle = entity.color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(entity.sx, entity.sy, r, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = entity.color;
    ctx.globalAlpha *= 0.9;
    ctx.beginPath();
    ctx.arc(entity.sx, entity.sy, r * 0.22, 0, Math.PI * 2);
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.globalAlpha = visible ? 0.96 : 0.1;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#f7fbff';
    ctx.font = starFont(starClamp(9 * starmapCamera.k, 8, 13), 800);
    ctx.fillText(String(entity.count), entity.sx, entity.sy + 0.5);
    const labelSize = starClamp(
      13 * Math.max(0.9, Math.min(1.45, starmapCamera.k)) * (1 + 0.24 * hover),
      10.5, 18
    );
    const labelY = entity.y < STAR_WORLD.cy
      ? entity.sy + r + labelSize + 7
      : entity.sy - r - labelSize * 0.7 - 5;
    ctx.font = starFont(labelSize, 700);
    ctx.lineWidth = Math.max(2.5, labelSize * 0.2);
    ctx.strokeStyle = 'rgba(4,13,24,.8)';
    ctx.fillStyle = hover > 0.28 ? '#ffffff' : '#dbe9fb';
    ctx.strokeText(entity.name, entity.sx, labelY);
    ctx.fillText(entity.name, entity.sx, labelY);
    if (starmapSelected === entity.key || hover > 0.27) {
      ctx.strokeStyle = 'rgba(255,255,255,.42)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(entity.sx, entity.sy, r * 1.35, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }
  function drawStarTeacher(ctx, entity, now) {
    const visible = starIsVisible(entity);
    const hover = starClamp(entity.proximity, 0, 1);
    const selected = starmapSelected === entity.key;
    const base = entity.baseRadius * starmapCamera.k;
    const radius = base * (1 + 1.05 * hover) * (selected ? 1.12 : 1);
    const teacher = teacherForStar(entity) || {};
    const approved = !!teacher.approved;
    ctx.save();
    ctx.globalAlpha = visible ? 1 : 0.12;
    const halo = ctx.createRadialGradient(
      entity.sx, entity.sy, 0, entity.sx, entity.sy, Math.max(12, radius * 3.2)
    );
    halo.addColorStop(0, approved ? 'rgba(255,213,111,.25)' : 'rgba(127,179,234,.18)');
    halo.addColorStop(1, 'rgba(4,13,24,0)');
    ctx.fillStyle = halo;
    ctx.fillRect(
      entity.sx - radius * 3.4, entity.sy - radius * 3.4,
      radius * 6.8, radius * 6.8
    );
    ctx.shadowColor = approved ? 'rgba(255,213,111,.85)' : (entity.color + 'cc');
    ctx.shadowBlur = (approved ? 15 : 10) * Math.min(1.7, starmapCamera.k);
    ctx.fillStyle = approved ? '#ffd166' : entity.color;
    ctx.beginPath();
    for (let point = 0; point < 10; point += 1) {
      const starRadius = point % 2 ? radius * 0.4 : radius * 1.35;
      const angle = (-Math.PI / 2) + point * Math.PI / 5;
      const x = entity.sx + Math.cos(angle) * starRadius;
      const y = entity.sy + Math.sin(angle) * starRadius;
      if (point === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    ctx.fill();
    ctx.shadowBlur = 0;
    const labelSize = starClamp(
      12.5 * Math.max(0.9, Math.min(1.4, starmapCamera.k)) * (1 + 0.46 * hover),
      10.5, 22
    );
    const labelRight = entity.x >= STAR_WORLD.cx;
    const offset = radius + 9 + hover * 4;
    const labelX = entity.sx + (labelRight ? offset : -offset);
    const labelY = entity.sy + 0.5;
    const labelText = String(teacher.name || teacher.display_name || entity.name);
    ctx.font = starFont(labelSize, selected || hover > 0.5 ? 700 : 600);
    ctx.textAlign = labelRight ? 'left' : 'right';
    ctx.textBaseline = 'middle';
    if (hover > 0.2 || selected) {
      const metrics = ctx.measureText(labelText);
      const paddingX = 7;
      const boxWidth = metrics.width + paddingX * 2;
      const boxHeight = labelSize + 8;
      const boxX = labelRight ? labelX - paddingX : labelX - boxWidth + paddingX;
      const boxY = labelY - boxHeight / 2;
      ctx.fillStyle = 'rgba(4,15,28,.8)';
      ctx.strokeStyle = approved
        ? 'rgba(255,213,111,.42)' : 'rgba(127,179,234,.32)';
      ctx.lineWidth = 1;
      starRoundRect(ctx, boxX, boxY, boxWidth, boxHeight, 5);
      ctx.fill();
      ctx.stroke();
    }
    ctx.lineWidth = Math.max(2.2, labelSize * 0.2);
    ctx.strokeStyle = 'rgba(3,11,21,.86)';
    ctx.strokeText(labelText, labelX, labelY);
    ctx.fillStyle = approved ? '#ffe6a8' : (hover > 0.25 ? '#ffffff' : '#d6e5f8');
    ctx.fillText(labelText, labelX, labelY);
    if (selected || hover > 0.45) {
      ctx.strokeStyle = approved ? 'rgba(255,225,145,.9)' : 'rgba(160,211,255,.9)';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(entity.sx, entity.sy, radius * 2.4, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }
  function drawStarLens(ctx, now) {
    if (!starmapPointer.active) return;
    const active = starmapHovered
      ? starmapEntities.get(starmapHovered) : null;
    const radius = active ? 78 : 58;
    const pulse = 1 + 0.035 * Math.sin(now * 0.002);
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    const ring = ctx.createRadialGradient(
      starmapPointer.x, starmapPointer.y, radius * 0.55,
      starmapPointer.x, starmapPointer.y, radius * 1.25
    );
    ring.addColorStop(0, 'rgba(100,192,242,.075)');
    ring.addColorStop(0.72, 'rgba(100,192,242,.03)');
    ring.addColorStop(1, 'rgba(100,192,242,0)');
    ctx.fillStyle = ring;
    ctx.beginPath();
    ctx.arc(
      starmapPointer.x, starmapPointer.y, radius * 1.25 * pulse,
      0, Math.PI * 2
    );
    ctx.fill();
    ctx.strokeStyle = active
      ? 'rgba(189,225,255,.38)' : 'rgba(120,190,230,.18)';
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 6]);
    ctx.lineDashOffset = -now * 0.006;
    ctx.beginPath();
    ctx.arc(starmapPointer.x, starmapPointer.y, radius * pulse, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);
    starmapRipples = starmapRipples.filter((ripple) => now - ripple.started < 1300);
    starmapRipples.forEach((ripple) => {
      const progress = (now - ripple.started) / 1300;
      const ringRadius = 12 + progress * 92;
      ctx.strokeStyle = 'rgba(126,200,246,' + (0.16 * (1 - progress)).toFixed(3) + ')';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(ripple.x, ripple.y, ringRadius, 0, Math.PI * 2);
      ctx.stroke();
    });
    ctx.restore();
  }
  function initStarMap() {
    if (starmapBound) return;
    const canvas = $('home-starmap-canvas');
    const stage = $('starmap-stage');
    if (!canvas || !stage) return;
    starmapBound = true;
    starmapCanvas = canvas;
    starmapCtx = canvas.getContext('2d');
    activeHomeView = 'map';
    setHomeView(activeHomeView);
    syncGalleryInsets();
    resizeStarCanvas(true);
    startStarMapLoop();

    document.querySelectorAll('[data-home-view]').forEach((button) => {
      button.addEventListener('click', () => setHomeView(button.dataset.homeView));
    });
    document.querySelectorAll('[data-starmap-zoom]').forEach((button) => {
      button.addEventListener('click', () => {
        const action = button.dataset.starmapZoom;
        hideStarTooltip();
        if (action === 'reset') {
          animateStarCamera(Object.assign({}, starmapHomeCamera));
        } else if (action === 'in') {
          zoomStarAt({ x: starmapWidth / 2, y: starmapHeight / 2 }, 1.22);
        } else {
          zoomStarAt({ x: starmapWidth / 2, y: starmapHeight / 2 }, 0.82);
        }
      });
    });
    const detail = $('starmap-detail');
    if (detail) {
      detail.addEventListener('click', (event) => {
        if (event.target.closest('[data-detail-close]')) {
          clearStarSelection();
          return;
        }
        const teacherButton = event.target.closest('[data-star-teacher]');
        if (teacherButton) {
          selectStarKey(starTeacherKey(teacherButton.dataset.starTeacher), true);
          return;
        }
        const deptButton = event.target.closest('[data-star-dept-filter]');
        if (deptButton) {
          activeDepartment = deptButton.dataset.starDeptFilter || '';
          renderHomeCards(lastTeachersPayload);
        }
      });
    }

    canvas.addEventListener('pointerdown', (event) => {
      if (event.button !== 0) return;
      starmapCameraTween = null;
      hideStarTooltip();
      const point = starCanvasPoint(event);
      starmapDrag = {
        startX: point.x, startY: point.y,
        lastX: point.x, lastY: point.y, moved: false,
      };
      starmapPointer = { x: point.x, y: point.y, active: true };
      canvas.classList.add('is-dragging');
      if (canvas.setPointerCapture) {
        try { canvas.setPointerCapture(event.pointerId); } catch (err) { /* ignore */ }
      }
    });
    canvas.addEventListener('pointermove', (event) => {
      const point = starCanvasPoint(event);
      starmapPointer = { x: point.x, y: point.y, active: true };
      if (starmapDrag) {
        const dx = point.x - starmapDrag.lastX;
        const dy = point.y - starmapDrag.lastY;
        if (Math.hypot(
          point.x - starmapDrag.startX, point.y - starmapDrag.startY
        ) > 4) {
          starmapDrag.moved = true;
        }
        if (starmapDrag.moved) {
          starmapCamera.x += dx;
          starmapCamera.y += dy;
          event.preventDefault();
        }
        starmapDrag.lastX = point.x;
        starmapDrag.lastY = point.y;
        return;
      }
      const now = performance.now();
      const moved = Math.hypot(
        point.x - starmapLastPointer.x, point.y - starmapLastPointer.y
      );
      if (moved > 10 && now - starmapLastRipple > 110) {
        starmapRipples.push({ x: point.x, y: point.y, started: now });
        if (starmapRipples.length > 6) starmapRipples.shift();
        starmapLastRipple = now;
      }
      starmapLastPointer = { x: point.x, y: point.y };
    });
    const finishDrag = () => {
      if (!starmapDrag) return;
      if (starmapDrag.moved) starmapSuppressClick = Date.now() + 300;
      starmapDrag = null;
      canvas.classList.remove('is-dragging');
    };
    canvas.addEventListener('pointerup', finishDrag);
    canvas.addEventListener('pointercancel', finishDrag);
    canvas.addEventListener('pointerleave', () => {
      starmapPointer.active = false;
      hideStarTooltip();
    });
    canvas.addEventListener('click', (event) => {
      if (Date.now() < starmapSuppressClick) return;
      const point = starCanvasPoint(event);
      const node = findStarNodeAt(point.x, point.y);
      if (node) selectStarKey(node.key, true);
      else clearStarSelection();
    });
    canvas.addEventListener('dblclick', (event) => {
      const point = starCanvasPoint(event);
      const node = findStarNodeAt(point.x, point.y);
      if (!node || node.type !== 'teacher') return;
      const teacher = teacherForStar(node);
      if (teacher && teacher.homepage_url) {
        window.open(withToken(teacher.homepage_url), '_blank', 'noopener');
      }
    });
    canvas.addEventListener('wheel', (event) => {
      event.preventDefault();
      const point = starCanvasPoint(event);
      hideStarTooltip();
      zoomStarAt(point, event.deltaY < 0 ? 1.1 : 0.91);
    }, { passive: false });
    window.addEventListener('resize', () => {
      syncGalleryInsets();
      resizeStarCanvas(false);
    });
    if (window.ResizeObserver) {
      const observer = new ResizeObserver(() => {
        resizeStarCanvas(false);
      });
      observer.observe(stage);
    }
    window.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        clearStarSelection();
        hideStarTooltip();
      }
    });
  }

  function renderHomeCards(payload) {
    if (!$('home-grid')) return;
    const teachers = payload.teachers || [];
    const approvedCount = teachers.filter((t) => t.approved).length;
    const paperCount = teachers.reduce((sum, t) => sum + Number(t.papers || 0), 0);
    const builtCount = teachers.filter((t) => t.has_homepage).length;
    const departments = Array.from(new Set(teachers.map(departmentOf)));
    const departmentCounts = new Map();
    teachers.forEach((t) => {
      const department = departmentOf(t);
      departmentCounts.set(department, (departmentCounts.get(department) || 0) + 1);
    });
    $('home-teacher-count').textContent = teachers.length;
    $('home-approved-count').textContent = approvedCount;
    $('home-paper-count').textContent = paperCount;
    $('home-built-count').textContent = builtCount;
    $('home-dept-count').textContent = departments.length;

    if (activeDepartment && departments.indexOf(activeDepartment) < 0) {
      activeDepartment = '';
    }
    const query = String(($('home-search').value || '')).trim().toLowerCase();
    const matched = teachers.filter((t) => {
      if (!query) return true;
      const haystack = [
        t.name, t.display_name, t.department, t.affiliation, t.tagline,
        (t.research_areas || []).join(' ')
      ].join(' ').toLowerCase();
      return haystack.indexOf(query) >= 0;
    });
    const approvalMatched = matched.filter((t) => {
      if (!activeApproval) return true;
      return activeApproval === 'approved' ? !!t.approved : !t.approved;
    });
    const visible = approvalMatched.filter(
      (t) => !activeDepartment || departmentOf(t) === activeDepartment
    );
    const hint = ['共 ' + teachers.length + ' 位导师', departments.length + ' 个院系',
      '主页 ' + builtCount + ' 个'];
    if (activeApproval) {
      hint.push(activeApproval === 'approved' ? '仅已通过' : '仅未通过');
    }
    if (query || activeDepartment || activeApproval) {
      hint.push('筛选出 ' + visible.length + ' 位');
    }
    $('home-hint').textContent = teachers.length ? hint.join(' · ') : '暂无导师数据';

    const filters = $('home-filters');
    const chip = (label, count, value, color) => (
      '<button type="button" class="home-chip" data-dept="' + esc(value) + '"'
      + ' aria-pressed="' + (activeDepartment === value ? 'true' : 'false') + '"'
      + (color ? ' style="--chip:' + color + '"' : '') + '>'
      + (color ? '<span class="swatch"></span>' : '')
      + '<span>' + esc(label) + '</span><span class="n">' + count + '</span>'
      + '</button>'
    );
    const approvalChip = (label, count, value) => (
      '<button type="button" class="home-chip" data-approval="' + esc(value) + '"'
      + ' aria-pressed="' + (activeApproval === value ? 'true' : 'false') + '">'
      + '<span>' + esc(label) + '</span><span class="n">' + count + '</span>'
      + '</button>'
    );
    const orderedDepartments = departments.slice().sort((a, b) => {
      const aFallback = a === '未分类' || a === '其他';
      const bFallback = b === '未分类' || b === '其他';
      if (aFallback !== bFallback) return aFallback ? 1 : -1;
      if (departmentCounts.get(b) !== departmentCounts.get(a)) {
        return departmentCounts.get(b) - departmentCounts.get(a);
      }
      return a.localeCompare(b, 'zh-Hans-CN');
    });
    filters.innerHTML = teachers.length
      ? (
        approvalChip('全部状态', teachers.length, '')
        + approvalChip('已通过', approvedCount, 'approved')
        + approvalChip('未通过', teachers.length - approvedCount, 'pending')
        + '<span class="home-filter-divider" aria-hidden="true"></span>'
        + chip('全部', teachers.length, '', '')
        + orderedDepartments.map((department) => chip(
          department, departmentCounts.get(department) || 0, department,
          departmentColor(department)
        )).join('')
      )
      : '';

    const grid = $('home-grid');
    if (!teachers.length) {
      renderStarMap([], []);
      grid.innerHTML = '<div class="home-empty">暂无导师数据。上传教师提交包并生成报告后，可在这里生成个人主页。</div>';
      return;
    }
    renderStarMap(teachers, visible);
    if (!visible.length) {
      let message;
      if (activeDepartment) {
        message = '“' + esc(activeDepartment) + '”下没有匹配的导师。'
          + (query || activeApproval ? '试试清空搜索或切换筛选条件。' : '换一个院系看看。');
      } else if (activeApproval) {
        message = activeApproval === 'approved'
          ? '当前没有已通过的导师。'
          : '当前没有未通过的导师。';
      } else {
        message = '没有匹配“' + esc(query) + '”的导师。';
      }
      grid.innerHTML = '<div class="home-empty">' + message + '</div>';
      return;
    }

    const renderHomeCard = (teacher, department) => {
      const approved = !!teacher.approved;
      const color = departmentColor(department);
      const areas = cleanAreas(teacher)
        .map((area) => '<span class="home-tag">' + esc(area) + '</span>').join('');
      const tagline = displayTagline(teacher);
      const homeLabel = teacher.has_homepage ? '进入主页' : '查看主页';
      const status = '<span class="badge ' + (approved ? 'ok' : 'no') + ' home-status">'
        + (approved ? '已通过' : '未通过') + '</span>';
      const reportLink = teacher.has_report
        ? '<a class="btn ghost small" href="' + esc(withToken(teacher.report_url)) + '" target="_blank" rel="noopener">官方报告</a>'
        : '';
      const reviewLink = IS_REVIEWER
        ? '<a class="btn ghost small" href="' + esc(withToken(teacher.review_url)) + '">审核对比</a>'
        : ((IS_EDITOR || IS_ADMIN)
          ? '<a class="btn ghost small" href="/report/'
            + encodeURIComponent(teacher.name) + '/edit">编辑报告</a>'
          : '');
      const affiliation = department === '未分类'
        ? (teacher.affiliation || '单位待补充')
        : department;
      return '<article class="home-card" style="--dept:' + color + '">'
        + '<div class="home-card-top">'
        + '<span class="home-avatar" aria-hidden="true">' + esc(String(teacher.name || '?').slice(0, 1)) + '</span>'
        + '<div style="min-width:0"><h3><a href="' + esc(withToken(teacher.homepage_url)) + '">' + esc(teacher.display_name || teacher.name) + '</a></h3>'
        + '<p class="home-aff"><span class="aff-dot"></span>' + esc(affiliation) + '</p></div>'
        + status + '</div>'
        + '<p class="home-tagline">' + esc(tagline) + '</p>'
        + '<div class="home-tags">' + (areas || '<span class="home-tag">研究方向待整理</span>') + '</div>'
        + '<div class="home-card-foot"><span>' + Number(teacher.papers || 0) + ' 篇论文</span>'
        + '<span>' + (teacher.has_homepage ? '主页已生成' : '待生成主页') + '</span>'
        + '<div class="actions"><a class="btn small" href="' + esc(withToken(teacher.homepage_url)) + '">' + homeLabel + '</a>'
        + reportLink + reviewLink + '</div></div>'
        + '</article>';
    };

    const groups = new Map();
    visible.forEach((teacher) => {
      const department = departmentOf(teacher);
      if (!groups.has(department)) groups.set(department, []);
      groups.get(department).push(teacher);
    });
    const ordered = Array.from(groups.entries()).sort((a, b) => {
      const aFallback = a[0] === '未分类' || a[0] === '其他';
      const bFallback = b[0] === '未分类' || b[0] === '其他';
      if (aFallback !== bFallback) return aFallback ? 1 : -1;
      if (b[1].length !== a[1].length) return b[1].length - a[1].length;
      return a[0].localeCompare(b[0], 'zh-Hans-CN');
    });
    grid.innerHTML = ordered.map(([department, items], index) => {
      const color = departmentColor(department);
      const number = String(index + 1).padStart(2, '0');
      return '<h3 class="home-group-title" style="--dept:' + color + '">'
        + '<span class="group-dot"></span>'
        + '<span class="group-index">' + number + '</span>'
        + '<span class="group-name">' + esc(department) + '</span>'
        + '<span class="hint">' + items.length + ' 位导师</span></h3>'
        + items.map((teacher) => renderHomeCard(teacher, department)).join('');
    }).join('');
  }

  function renderTeachers(payload) {
    const teachers = payload.teachers || [];
    lastTeachersPayload = payload;
    const approvedCount = teachers.filter((t) => t.approved).length;
    const teacherHint = $('teacher-hint');
    if (teacherHint) {
      teacherHint.textContent = '共 ' + teachers.length
        + ' 位 · 已通过 ' + approvedCount + ' 位';
    }
    renderHomeCards(payload);
    const body = $('teacher-body');
    if (!body) return;
    if (!teachers.length) {
      body.innerHTML = '<tr><td colspan="6" class="empty">暂无数据。上传教师提交包后，这里会出现画像。</td></tr>';
      return;
    }
    body.innerHTML = teachers.map((t) => {
      const badges = [
        t.has_homepage ? '<span class="badge ok">主页</span>' : '<span class="badge no">无主页</span>',
        t.has_report ? '<span class="badge ok">报告</span>' : '<span class="badge no">无报告</span>',
        t.has_dashboard ? '<span class="badge ok">数据看板</span>' : '',
        t.has_snapshot ? '<span class="badge ok">提交快照</span>' : ''
      ].join('');
      const approved = !!t.approved;
      const statusMeta = t.status_updated_at
        ? '<div class="muted">' + esc(formatTime(t.status_updated_at))
          + (t.status_updated_by ? ' · ' + esc(t.status_updated_by) : '')
          + '</div>'
        : '';
      const statusHtml = '<span class="badge ' + (approved ? 'ok' : 'no') + '">'
        + (approved ? '已通过' : '未通过') + '</span>' + statusMeta;
      const statusAction = IS_ADMIN
        ? '<button class="btn ' + (approved ? 'ghost' : '') + ' small status-toggle" '
          + 'type="button" data-teacher="' + esc(t.name) + '" '
          + 'data-approved="' + (approved ? '1' : '0') + '">'
          + (approved ? '取消通过' : '标记通过') + '</button>'
        : '';
      const deleteAction = IS_ADMIN
        ? '<button class="btn danger small delete-teacher" type="button" '
          + 'data-teacher="' + esc(t.name) + '">删除</button>'
        : '';
      const actions = [];
      actions.push('<a class="btn small" href="' + esc(withToken(t.homepage_url)) + '" target="_blank" rel="noopener">主页</a>');
      actions.push('<a class="btn ghost small" href="' + esc(withToken(t.review_url)) + '">'
        + (IS_REVIEWER ? '审核对比'
          : ((IS_EDITOR || IS_ADMIN) ? '阅读' : '查看 / 审核')) + '</a>');
      if (IS_ADMIN || IS_EDITOR) {
        actions.push('<a class="btn ghost small" href="/report/' + encodeURIComponent(t.name)
          + '/edit">编辑报告</a>');
      }
      actions.push('<a class="btn ghost small" href="' + esc(withToken(t.dashboard_url)) + '" target="_blank" rel="noopener">数据看板</a>');
      if (IS_ADMIN) {
        actions.push('<button class="btn ghost small build-homepage" type="button" data-teacher="'
          + esc(t.name) + '">' + (t.has_homepage ? '重建主页' : '生成主页') + '</button>');
      }
      if (t.has_report) {
        actions.push('<a class="btn ghost small" href="' + esc(withToken(t.report_url)) + '" target="_blank" rel="noopener">报告</a>');
        actions.push('<a class="btn ghost small" href="' + esc(withToken(t.download_url)) + '">下载</a>');
      }
      return '<tr>'
        + '<td><div class="teacher">' + esc(t.display_name || t.name) + '</div>'
        + (t.department ? '<div class="muted">' + esc(t.department) + '</div>' : '')
        + '</td>'
        + '<td>' + statusHtml + '</td>'
        + '<td>' + Number(t.papers || 0) + ' 篇</td>'
        + '<td class="muted">' + esc(formatTime(t.updated_at)) + '</td>'
        + '<td>' + badges + '</td>'
        + '<td><div class="actions">' + actions.join('') + statusAction + deleteAction + '</div></td>'
        + '</tr>';
    }).join('');
  }

  async function loadTeachers() {
    const teacherHint = $('teacher-hint');
    const homeHint = $('home-hint');
    if (!teacherHint && !homeHint) return;
    if (teacherHint) teacherHint.textContent = '加载中…';
    try {
      renderTeachers(await api('/api/teachers'));
    } catch (err) {
      if (teacherHint) teacherHint.textContent = '加载失败';
      const body = $('teacher-body');
      if (body) body.innerHTML = '<tr><td colspan="6" class="empty">' + esc(err.message) + '</td></tr>';
      if (homeHint) homeHint.textContent = '加载失败';
      const loading = $('starmap-loading');
      if (loading) {
        loading.hidden = false;
        loading.textContent = '星图加载失败：' + err.message;
      }
    }
  }

  const homeSearch = $('home-search');
  if (homeSearch) {
    homeSearch.addEventListener('input', () => renderHomeCards(lastTeachersPayload));
  }
  const homeFilters = $('home-filters');
  if (homeFilters) {
    homeFilters.addEventListener('click', (event) => {
      const approval = event.target.closest('[data-approval]');
      if (approval) {
        activeApproval = approval.dataset.approval || '';
        renderHomeCards(lastTeachersPayload);
        return;
      }
      const chip = event.target.closest('[data-dept]');
      if (!chip) return;
      activeDepartment = chip.dataset.dept || '';
      renderHomeCards(lastTeachersPayload);
    });
  }
  const rebuildBtn = $('rebuild-homepages');
  if (rebuildBtn) {
    rebuildBtn.addEventListener('click', async () => {
      if (!confirm('将依次为所有已有教师重新生成非官方个人主页（可能调用模型与公开网络检索）。继续？')) {
        return;
      }
      const btn = $('rebuild-homepages');
      btn.disabled = true;
      try {
        const data = await api('/api/homepages/rebuild', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ include_web: true })
        });
        $('home-hint').textContent = '已加入队列：' + data.count + ' 位导师'
          + ((data.skipped || []).length ? '，跳过 ' + data.skipped.length + ' 位' : '');
        await loadQueue();
      } catch (err) {
        alert('批量重建失败：' + err.message);
      } finally {
        btn.disabled = false;
      }
    });
  }

  const teacherBody = $('teacher-body');
  if (teacherBody) teacherBody.addEventListener('click', async (event) => {
    const deleteBtn = event.target.closest('.delete-teacher');
    if (deleteBtn) {
      const teacherName = deleteBtn.getAttribute('data-teacher') || '';
      const typed = prompt(
        '删除教师「' + teacherName + '」会同时删除其数据、个人主页、报告、数据看板、'
        + '审核意见与任务记录，且不可恢复。\\n请输入教师姓名确认删除：'
      );
      if (typed === null) return;
      if (typed.trim() !== teacherName) {
        alert('姓名不匹配，已取消删除');
        return;
      }
      deleteBtn.disabled = true;
      try {
        const result = await api(
          '/api/teachers/' + encodeURIComponent(teacherName),
          {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ confirm: teacherName })
          }
        );
        if (result && result.errors && result.errors.length) {
          alert('删除完成，但部分文件清理失败：\\n' + result.errors.join('\\n'));
        }
        await loadTeachers();
        await loadQueue();
        loadPendingChanges();
      } catch (err) {
        alert('删除失败：' + err.message);
        deleteBtn.disabled = false;
      }
      return;
    }

    const homeBtn = event.target.closest('.build-homepage');
    if (homeBtn) {
      const teacherName = homeBtn.getAttribute('data-teacher') || '';
      if (!confirm('生成「' + teacherName + '」的非官方个人主页？将基于已入库材料，并可能检索公开网络信息。')) {
        return;
      }
      homeBtn.disabled = true;
      try {
        await api('/api/teachers/' + encodeURIComponent(teacherName) + '/homepage', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ include_web: true })
        });
        const hintEl = $('form-hint') || $('teacher-hint');
        if (hintEl) hintEl.textContent = '主页任务已加入队列：' + teacherName;
        await loadQueue();
      } catch (err) {
        alert('生成主页失败：' + err.message);
        homeBtn.disabled = false;
      }
      return;
    }

    const btn = event.target.closest('.status-toggle');
    if (!btn) return;
    const teacherName = btn.getAttribute('data-teacher') || '';
    const nextApproved = btn.getAttribute('data-approved') !== '1';
    if (!confirm((nextApproved ? '标记为通过：' : '取消通过：') + teacherName + '？')) {
      return;
    }
    btn.disabled = true;
    try {
      await api(
        '/api/teachers/' + encodeURIComponent(teacherName) + '/status',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ approved: nextApproved })
        }
      );
      await loadTeachers();
    } catch (err) {
      alert('更新通过状态失败：' + err.message);
      btn.disabled = false;
    }
  });

  const hasUpload = !!$('upload-form');
  const hasGallery = !!$('home-grid');
  const hasTeacherTable = !!$('teacher-body');
  const hasQueue = !!$('queue-body');
  const hasPending = !!$('pending-wrap');

  if (hasGallery) initStarMap();
  if (hasUpload) applyMode();
  if (hasGallery || hasTeacherTable) loadTeachers();
  if (!IS_REVIEWER && hasQueue) {
    loadQueue();
    setInterval(loadQueue, 2500);
  }
  if (!IS_REVIEWER && hasPending) {
    loadPendingChanges();
    setInterval(loadPendingChanges, 15000);
  }
})();
</script>

</body>
</html>
"""

_LOGIN_CSS = """
:root{--ink:#14203a;--muted:#64708a;--line:#e4e9f2;--bg:#eef2f9;--card:#fff;
--accent:#3056d3;--danger:#c93c4b;--radius:18px}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:var(--bg);color:var(--ink);
font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
padding:28px 18px}
.card{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);
border-radius:var(--radius);box-shadow:0 18px 48px rgba(20,32,58,.1);overflow:hidden}
.login-mark{display:block;width:64px;height:64px;margin:24px 28px 0;border-radius:15px;
  border:0;box-shadow:0 8px 24px rgba(17,18,20,.08)}
.head{background:#fff;border-bottom:1px solid var(--line);color:var(--ink);padding:18px 28px 22px}
.head .eyebrow{font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:var(--accent);font-weight:700}
.head h1{margin:8px 0 4px;font-size:24px;font-family:Georgia,"Noto Serif SC",serif}
.head p{margin:0;color:var(--muted);font-size:13px}
form{padding:24px 28px 8px;display:grid;gap:14px}
label{display:grid;gap:6px;font-size:13px;color:var(--muted);font-weight:600}
input{border:1px solid var(--line);border-radius:10px;padding:11px 12px;font:inherit;
background:#fff;color:var(--ink);width:100%}
input:focus{outline:2px solid rgba(48,86,211,.2);border-color:var(--accent)}
.btn{border:0;border-radius:10px;background:var(--accent);color:#fff;font:inherit;
font-weight:700;padding:12px 16px;cursor:pointer;margin-top:2px}
.btn:hover{filter:brightness(1.08)}
.error{display:none;background:#fde9ec;color:#a52332;border-radius:10px;
padding:10px 12px;font-size:13px;line-height:1.5}
.error:not(:empty){display:block}
.hint{padding:0 28px 20px;font-size:12px;color:var(--muted);line-height:1.65}
.hint code{background:#f1f4fa;padding:1px 5px;border-radius:4px;color:#2c4bb3}
.foot{padding:14px 28px 22px;color:var(--muted);font-size:11.5px;border-top:1px solid var(--line)}
.foot a{color:var(--accent)}
.opt{font-weight:400;color:var(--muted)}
.reviewer-login{margin:0 28px 4px;border-top:1px solid var(--line);padding-top:14px}
.reviewer-login summary{cursor:pointer;font-size:13px;font-weight:700;color:var(--ink)}
.reviewer-login form{padding:14px 0 0}
.reviewer-login .hint{padding:10px 0 0}

"""

_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/favicon.svg?v=20261204b" type="image/svg+xml">
<link rel="icon" href="/favicon.ico?v=20261204b" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=20261204b">
<link rel="manifest" href="/site.webmanifest?v=20261204b">
<meta name="theme-color" content="#0b0b0c">
<meta name="referrer" content="same-origin">
<title>登录 · Check-Mentor</title>
<style>__CSS__</style>
</head>
<body>
<main class="card">
  <img class="login-mark" src="/assets/logo-mark.svg?v=20261204b" alt="Check-Mentor">
  <header class="head">
    <div class="eyebrow">CHECK-MENTOR · ACCESS CONTROL</div>
    <h1>登录以继续</h1>
    <p>此服务仅对授权人员开放。请使用管理员分配的账号登录。</p>
  </header>
  <form method="post" action="/login" autocomplete="on">
    <input type="hidden" name="csrf_token" value="__CSRF__">
    <input type="hidden" name="next" value="__NEXT__">
    <label>用户名
      <input name="username" value="__USERNAME__" required autofocus
             autocomplete="username" maxlength="64" spellcheck="false">
    </label>
    <label>密码
      <input type="password" name="password" required
             autocomplete="current-password" maxlength="1024">
    </label>
    <label><span class="opt">动态验证码（如已启用 TOTP）</span>
      <input name="totp" inputmode="numeric" pattern="[0-9]*" maxlength="6"
             autocomplete="one-time-code" placeholder="6 位数字，未启用可留空">
    </label>
    <div class="error">__ERROR__</div>
    <button class="btn" type="submit">登录</button>
  </form>
  __REVIEWER_LOGIN__
  <div class="hint">__SETUP_HINT__</div>
  <div class="foot">连续失败会触发账号锁定与 IP 限速；所有登录事件均记录审计日志。<br>
  开源地址：<a href="https://github.com/Srusru6/Check-Mentor-finnal" target="_blank" rel="noopener">GitHub · Srusru6/Check-Mentor-finnal</a></div>
</main>
</body>
</html>"""


def _render_login_page(
    *,
    csrf: str,
    next_url: str,
    error: str = "",
    username: str = "",
    setup_hint: str = "",
    status_code: int = 200,
    retry_after: int = 0,
    reviewer_enabled: bool = False,
    reviewer_error: str = "",
) -> HTMLResponse:
    body = _LOGIN_HTML
    reviewer_html = ""
    if reviewer_enabled:
        error_html = (
            f'<div class="error">{html.escape(reviewer_error)}</div>'
            if reviewer_error
            else '<div class="error"></div>'
        )
        reviewer_html = (
            '<details class="reviewer-login"'
            + (" open" if reviewer_error else "")
            + "><summary>审核人员登录（统一密码）</summary>"
            '<form method="post" action="/login" autocomplete="off">'
            f'<input type="hidden" name="csrf_token" value="{html.escape(csrf, quote=True)}">'
            f'<input type="hidden" name="next" value="{html.escape(next_url, quote=True)}">'
            '<input type="hidden" name="login_as" value="reviewer">'
            '<label>审核密码<input type="password" name="password" required '
            'autocomplete="current-password" maxlength="1024"></label>'
            f"{error_html}"
            '<button class="btn" type="submit">进入审核</button>'
            "</form>"
            '<div class="hint">审核账号只能查看报告、个人主页、数据看板与提交对比，'
            "并提交审核意见。报告修改由审核编辑在“编辑报告”中完成。"
            "</div></details>"
        )
    replacements = {
        "__CSS__": _LOGIN_CSS,
        "__CSRF__": html.escape(csrf, quote=True),
        "__NEXT__": html.escape(next_url, quote=True),
        "__USERNAME__": html.escape(username, quote=True),
        "__ERROR__": html.escape(error),
        "__SETUP_HINT__": setup_hint,
        "__REVIEWER_LOGIN__": reviewer_html,
    }
    for key, value in replacements.items():
        body = body.replace(key, value)
    response = HTMLResponse(body, status_code=status_code)
    if retry_after:
        response.headers["Retry-After"] = str(max(1, int(retry_after)))
    return response


def _site_nav(
    *, is_reviewer: bool, page: str, is_admin: bool = False, is_editor: bool = False
) -> str:
    """渲染顶部主导航；审核账号不显示上传入口。"""
    items: list[tuple[str, str, str, bool]] = [("/", "导师主页", "gallery", False)]
    if not is_reviewer and not is_editor:
        items.append(("/upload", "上传生成", "upload", False))
    items.append(("/review", "审核", "review", False))
    if is_admin:
        items.append(("/admin/users", "用户管理", "users", False))
        items.append(("/admin/activity", "使用审计", "activity", False))
    items.append((GITHUB_URL, "GitHub", "", True))
    links: list[str] = []
    for href, label, key, external in items:
        attrs = ' target="_blank" rel="noopener"' if external else ""
        active = (
            ' class="active" aria-current="page"'
            if key and key == page
            else ""
        )
        links.append(
            f'<a href="{html.escape(href, quote=True)}"{active}{attrs}>'
            f"{html.escape(label)}</a>"
        )
    return "".join(links)


def _account_block(request: Request, settings: Settings) -> str:
    if settings.auth_mode == "token":
        return (
            '<details class="token">'
            "<summary>API Token（当前为静态 Token 模式）</summary>"
            '<div class="row">'
            '<input id="token" type="text" autocomplete="off" placeholder="Bearer Token">'
            '<button class="btn ghost small" type="button" id="save-token">保存</button>'
            "</div>"
            '<div class="notice">Token 仅保存在当前标签页的 sessionStorage。'
            "生产环境建议改用登录会话模式。</div>"
            "</details>"
        )
    if settings.auth_mode != "session":
        return ""
    user = getattr(request.state, "user", None)
    session = getattr(request.state, "session", None)
    if user is None or session is None:
        return ""
    return (
        '<div class="account">'
        f'<span>已登录：<b>{html.escape(user.username)}</b>'
        f'（{html.escape(_role_label(user))}）</span>'
        '<form method="post" action="/logout">'
        f'<input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token, quote=True)}">'
        '<button class="btn ghost small" type="submit">退出登录</button>'
        "</form></div>"
    )


_REPORT_CSS = """
body{margin:0;background:#f4f6fb;color:#14203a;line-height:1.75;
font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
header{background:#fff;border-bottom:1px solid #e4e9f2;color:#14203a;
padding:22px clamp(18px,6vw,64px)}
header a{color:#64708a;text-decoration:none;margin-right:16px;font-size:13px}
header a:hover{color:#3056d3}
header h1{margin:8px 0 0;font-size:clamp(22px,3vw,32px);font-family:Georgia,"Noto Serif SC",serif}
main{max-width:900px;margin:26px auto;background:#fff;border:1px solid #e4e9f2;
border-radius:18px;padding:clamp(20px,5vw,52px);box-shadow:0 10px 30px rgba(20,32,58,.07)}
.report-body h1{font-size:28px;border-bottom:2px solid #e4e9f2;padding-bottom:10px}
.report-body h2{margin-top:32px;font-size:22px}
.report-body h3{margin-top:24px;font-size:17px}
.report-body sup.footnote-ref{font-size:.72em;vertical-align:super;line-height:0;margin-left:1px}
.report-body sup.footnote-ref a{color:#3056d3;font-weight:700;text-decoration:none}
.report-body .footnote{margin-top:34px;border-top:1px solid #e4e9f2;padding-top:12px;font-size:13px;color:#4c5a74}
.report-body .footnote ol{padding-left:22px}
.report-body .footnote li{margin:8px 0}
.report-body a.footnote-backref{text-decoration:none;margin-left:4px}
.report-body table{border-collapse:collapse;width:100%;margin:14px 0;font-size:13.5px}
.report-body th,.report-body td{border:1px solid #e4e9f2;padding:8px 10px;text-align:left}
.report-body code{background:#f1f4fa;padding:1px 5px;border-radius:4px}
.report-body pre{background:#f6f8fc;padding:14px;border-radius:10px;overflow:auto}
.report-body blockquote{margin:14px 0;padding:10px 16px;border-left:4px solid #3056d3;background:#f7f9ff}
.report-body img{max-width:100%}
@media print{header{display:none}main{border:0;box-shadow:none;margin:0;padding:0}}

"""


def _markdown_report_html(text: str) -> str:
    """把报告 Markdown 渲染为安全的 HTML（保留脚注）。"""
    safe_text = str(text or "").replace("<", "&lt;").replace(">", "&gt;")
    # 行首的 “>” 是 Markdown 引用标记；转义 HTML 时补回，避免引用被
    # 当成普通文本（HTML 标签仍因 “<” 被转义而无法注入）。
    safe_text = re.sub(r"(?m)^(\s*)&gt;", r"\1>", safe_text)
    try:
        import markdown as markdown_lib

        return markdown_lib.markdown(
            safe_text,
            extensions=["tables", "fenced_code", "sane_lists", "footnotes"],
        )
    except Exception:
        return f"<pre>{html.escape(safe_text)}</pre>"


_MD_BLOCK_START_RE = re.compile(
    r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*|```|~~~)"
)
_MD_LIST_ITEM_RE = re.compile(r"^([-*+]|\d+[.)])\s+")
_MD_FOOTNOTE_DEF_RE = re.compile(r"^\[\^([^\]]+)\]:")
_MD_HR_RE = re.compile(r"^(?:-\s*){3,}$|^(?:\*\s*){3,}$|^(?:_\s*){3,}$")


def _markdown_source_blocks(text: str) -> list[dict[str, Any]]:
    """把报告 Markdown 切成顶层块，并记录每块的源码起止行。

    行号从 0 开始。这里只服务于编辑器预览的源码映射；不追求完整解析
    Markdown，只需保证标题、段落、列表、表格、引用、代码块和脚注的
    起始行准确。
    """
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    blocks: list[dict[str, Any]] = []
    total = len(lines)
    index = 0

    def push(kind: str, start: int, end: int, **extra: Any) -> None:
        blocks.append(
            {"kind": kind, "start": start, "end": max(start, end), **extra}
        )

    def starts_block(line: str, *, allow_table: bool = True) -> bool:
        stripped = line.strip()
        if not stripped:
            return True
        if _MD_BLOCK_START_RE.match(stripped):
            return True
        if _MD_FOOTNOTE_DEF_RE.match(stripped):
            return True
        if _MD_HR_RE.match(stripped):
            return True
        if allow_table and "|" in stripped:
            return True
        return False

    while index < total:
        raw = lines[index]
        stripped = raw.strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("<!--"):
            while index < total and "-->" not in lines[index]:
                index += 1
            index += 1
            continue

        fence = re.match(r"^(```|~~~)", stripped)
        if fence:
            start = index
            marker = fence.group(1)
            index += 1
            while index < total and not lines[index].strip().startswith(marker):
                index += 1
            end = index if index < total else total - 1
            index += 1 if index < total else 0
            push("code", start, end)
            continue

        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            push(
                "heading",
                index,
                index,
                tag=f"h{len(heading.group(1))}",
                text=heading.group(2).strip(),
            )
            index += 1
            continue

        if _MD_HR_RE.match(stripped):
            push("hr", index, index)
            index += 1
            continue

        footnote = _MD_FOOTNOTE_DEF_RE.match(stripped)
        if footnote:
            label = footnote.group(1)
            start = index
            index += 1
            while (
                index < total
                and lines[index].strip()
                and not _MD_FOOTNOTE_DEF_RE.match(lines[index].strip())
            ):
                index += 1
            push("footnote", start, index - 1, label=label)
            continue

        if (
            "|" in stripped
            and index + 1 < total
            and re.match(r"^\s*\|?\s*:?-{2,}", lines[index + 1].strip())
        ):
            start = index
            index += 1
            while index < total and lines[index].strip() and "|" in lines[index]:
                index += 1
            push("table", start, index - 1)
            continue

        if stripped.startswith(">"):
            start = index
            index += 1
            while index < total and lines[index].strip():
                index += 1
            push("blockquote", start, index - 1)
            continue

        if _MD_LIST_ITEM_RE.match(stripped):
            start = index
            index += 1
            while index < total:
                current = lines[index]
                current_stripped = current.strip()
                if not current_stripped:
                    lookahead = index + 1
                    while lookahead < total and not lines[lookahead].strip():
                        lookahead += 1
                    if lookahead < total and (
                        _MD_LIST_ITEM_RE.match(lines[lookahead].strip())
                        or re.match(r"^\s{2,}", lines[lookahead])
                    ):
                        index = lookahead
                        continue
                    break
                if _MD_LIST_ITEM_RE.match(current_stripped) or re.match(
                    r"^\s{2,}", current
                ):
                    index += 1
                    continue
                break
            push("list", start, index - 1)
            continue

        start = index
        index += 1
        while index < total:
            if not lines[index].strip():
                break
            if starts_block(lines[index], allow_table=False):
                break
            index += 1
        push("paragraph", start, index - 1)

    return blocks


def _markdown_block_matches_element(block: dict[str, Any], element: Any) -> bool:
    tag = str(getattr(element, "name", "") or "").lower()
    kind = block.get("kind")
    if kind == "heading":
        return tag == block.get("tag")
    if kind == "paragraph":
        return tag == "p"
    if kind == "list":
        return tag in ("ul", "ol")
    if kind == "table":
        return tag == "table"
    if kind == "blockquote":
        return tag == "blockquote"
    if kind == "code":
        return tag == "pre"
    if kind == "hr":
        return tag == "hr"
    return False


def _markdown_preview_html(text: str) -> str:
    """渲染 Markdown 预览，并给每个顶层块写入源码行号。

    Python-Markdown 会把脚注放到文末；编辑器里把它移到“参考文献”标题之后，
    使预览顺序与源码一致，便于滚动同步和双向定位。
    """
    rendered = _markdown_report_html(text)
    blocks = _markdown_source_blocks(text)
    if not blocks:
        return rendered
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return rendered
    soup = BeautifulSoup(rendered, "html.parser")

    footnote_divs = soup.find_all("div", class_="footnote")
    if footnote_divs:
        reference_heading = None
        for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            heading_text = heading.get_text(" ", strip=True)
            if re.search(r"参考文献|references", heading_text, re.I):
                reference_heading = heading
                break
        if reference_heading is not None:
            cursor = reference_heading
            for div in footnote_divs:
                div.extract()
                cursor.insert_after(div)
                cursor = div

    footnote_blocks = [b for b in blocks if b.get("kind") == "footnote"]
    normal_blocks = [b for b in blocks if b.get("kind") != "footnote"]
    footnote_by_label = {
        str(block.get("label") or ""): block for block in footnote_blocks
    }

    pointer = 0
    for element in [
        child for child in soup.contents if getattr(child, "name", None)
    ]:
        classes = element.get("class") or []
        if element.name == "div" and "footnote" in classes:
            if footnote_blocks:
                element["data-src-start"] = str(footnote_blocks[0]["start"])
                element["data-src-end"] = str(footnote_blocks[-1]["end"])
            for item in element.find_all("li"):
                item_id = str(item.get("id") or "")
                label = item_id[3:] if item_id.startswith("fn:") else ""
                block = footnote_by_label.get(label)
                if block is None:
                    continue
                item["data-src-start"] = str(block["start"])
                item["data-src-end"] = str(block["end"])
                item["data-src-nested"] = "1"
            continue

        match = pointer
        while match < len(normal_blocks) and not _markdown_block_matches_element(
            normal_blocks[match], element
        ):
            match += 1
        if match >= len(normal_blocks):
            continue
        block = normal_blocks[match]
        element["data-src-start"] = str(block["start"])
        element["data-src-end"] = str(block["end"])
        pointer = match + 1

    return str(soup)


def _current_author(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user is not None:
        return str(getattr(user, "username", "") or "unknown")
    if getattr(request.state, "auth_via", "") == "token":
        return "token"
    return "local"


def _write_report_atomic(root: Path, teacher: str, content: str) -> Path:
    target = _artifact_path(root, teacher, f"{teacher}{REPORT_SUFFIX}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)
    return target


def _refresh_homepage_after_report(settings: Settings, teacher: str) -> None:
    """报告修改后，轻量重渲染已存在的主页（不调用模型）。"""
    data_root = settings.workspace / "data" / teacher
    content_path = data_root / HOMEPAGE_CONTENT_FILENAME
    if not content_path.is_file():
        return
    try:
        existing = json.loads(content_path.read_text(encoding="utf-8"))
        if existing.get("schema_version") != HOMEPAGE_SCHEMA_VERSION:
            return
    except Exception:
        return
    try:
        build_homepage(
            teacher,
            workspace_root=settings.workspace,
            refresh=False,
            include_web=False,
            use_llm=False,
        )
    except Exception:
        logger.warning("Report updated but homepage refresh failed: %s", teacher, exc_info=True)


_EDITOR_CSS = """
:root{
  --ink:#162033;--muted:#5f6b7f;--line:#e2e6ee;--bg:#f5f6f8;--card:#fff;
  --accent:#1f4e79;--accent-soft:#eef3f9;--green:#166534;--warn:#9a5b13;
  --danger:#a12a2a;--sans:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
  --serif:"Noto Serif SC","Songti SC","STSong",Georgia,serif;
}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;display:flex;flex-direction:column;background:var(--bg);color:var(--ink);
  font-family:var(--sans);font-size:14px;overflow:hidden}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.ed-bar{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;
  padding:10px 18px;background:#fff;border-bottom:1px solid var(--line);z-index:20}
.ed-bar-left{display:flex;align-items:center;gap:12px;flex-wrap:wrap;min-width:0}
.ed-back{font-size:12.5px;color:var(--muted)}
.ed-title{font-family:var(--serif);font-size:17px;font-weight:600}
.ed-author{font-size:11.5px;color:var(--accent);background:var(--accent-soft);
  border:1px solid #d6e2ee;border-radius:999px;padding:3px 9px;white-space:nowrap}
.ed-version{font-size:11.5px;color:var(--muted)}
.ed-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 14px;
  border:1px solid var(--accent);border-radius:8px;background:var(--accent);color:#fff;
  font:inherit;font-size:12.5px;font-weight:600;cursor:pointer;transition:.15s}
.btn:hover{background:#163a5c;text-decoration:none}
.btn:disabled{opacity:.55;cursor:not-allowed}
.btn.ghost{background:#fff;color:var(--accent);border-color:var(--line)}
.btn.ghost:hover{background:var(--accent-soft);border-color:#c7d4e2}
.ed-main{flex:1;min-height:0;display:grid;
  grid-template-columns:280px minmax(0,1fr) minmax(0,1fr) 340px}
.ed-main.hide-left{grid-template-columns:minmax(0,1fr) minmax(0,1fr) 340px}
.ed-main.hide-left .ed-submission{display:none}
.ed-main.hide-right{grid-template-columns:280px minmax(0,1fr) minmax(0,1fr)}
.ed-main.hide-right .ai-sidebar{display:none}
.ed-main.hide-left.hide-right{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
.ed-submission{display:flex;flex-direction:column;min-width:0;min-height:0;background:#fff;
  border-right:1px solid var(--line)}
.sub-head{padding:9px 11px;border-bottom:1px solid var(--line);flex:0 0 auto}
.sub-tabs{display:flex;gap:4px;background:#f1f5f9;border-radius:8px;padding:3px}
.sub-tab{border:0;background:transparent;color:var(--muted);font:inherit;font-size:11.5px;
  font-weight:600;padding:5px 8px;border-radius:6px;cursor:pointer;flex:1}
.sub-tab.active{background:#fff;color:var(--accent);box-shadow:0 1px 2px rgba(16,24,40,.08)}
.sub-body{flex:1;min-height:0;overflow:auto;padding:12px 13px 20px}
.sub-body[hidden]{display:none}
.sub-meta{font-size:10.5px;color:var(--muted);margin:0 0 10px;word-break:break-word}
.sub-note{font-size:10.5px;color:var(--muted);line-height:1.55;margin:14px 0 0;
  padding-top:10px;border-top:1px solid var(--line)}
.sub-empty{padding:18px 4px;color:var(--muted);font-size:12px;line-height:1.7}
.sub-block{border-bottom:1px solid var(--line);padding-bottom:12px;margin-bottom:12px}
.sub-block:last-of-type{border-bottom:0;margin-bottom:0;padding-bottom:0}
.sub-block h3{margin:0 0 6px;font-size:12px;letter-spacing:.04em;color:var(--accent);
  text-transform:uppercase}
.sub-block p{font-size:12px;line-height:1.7;color:#33415c;margin:0 0 8px}
.sub-block ul,.sub-block ol{padding-left:18px;margin:0 0 8px}
.sub-block li{font-size:12px;line-height:1.65;color:#33415c;margin:3px 0}
.sub-block h4,.sub-block h5{margin:12px 0 5px;font-size:12px;color:var(--ink)}
.ref-list{padding-left:18px;margin:0}
.ref-list li{margin:0 0 10px;font-size:12px;line-height:1.55;color:#33415c}
.ref-title{word-break:break-word}
.ref-title a{color:var(--accent)}
.ref-meta{font-size:10.5px;color:var(--muted);margin-top:2px}
.ed-pane{display:flex;flex-direction:column;min-width:0;min-height:0;border-right:1px solid var(--line);background:#fff}
.ed-toolbar{display:flex;align-items:center;gap:4px;flex-wrap:wrap;padding:8px 12px;
  border-bottom:1px solid var(--line);background:#fafbfd}
.ed-toolbar button{border:1px solid transparent;background:transparent;color:var(--ink);
  border-radius:6px;padding:5px 9px;font:inherit;font-size:12px;font-weight:600;cursor:pointer}
.ed-toolbar button:hover{background:var(--accent-soft);border-color:#d6e2ee}
.ed-toolbar .sep{width:1px;height:20px;background:var(--line);margin:0 4px}
#editor{flex:1;min-height:0;width:100%;border:0;resize:none;padding:20px 22px;
  font:13.5px/1.8 ui-monospace,"SFMono-Regular",Consolas,"Liberation Mono",monospace;
  color:#1c2738;background:#fff;outline:none;tab-size:2;scrollbar-gutter:stable;
  white-space:pre-wrap;overflow-wrap:break-word}
.ed-status{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:7px 14px;border-top:1px solid var(--line);background:#fafbfd;
  color:var(--muted);font-size:11.5px}
.ed-status .warn{color:var(--warn);font-weight:600}.ed-status .ok{color:var(--green);font-weight:600}
.ed-preview-pane{display:flex;flex-direction:column;min-width:0;min-height:0;background:#f8fafc}
.ed-preview-head{display:flex;justify-content:space-between;align-items:center;
  padding:9px 18px;border-bottom:1px solid var(--line);background:#fff;
  font-size:12px;color:var(--muted);font-weight:600}
.ed-preview{flex:1;overflow:auto;padding:26px clamp(18px,3vw,40px) 60px}
.ed-preview h1{font-family:var(--serif);font-size:28px;line-height:1.3;margin:0 0 18px;
  padding-bottom:10px;border-bottom:1px solid var(--line)}
.ed-preview h2{font-family:var(--serif);font-size:21px;margin:30px 0 12px;line-height:1.35}
.ed-preview h3{font-size:16.5px;margin:22px 0 8px}
.ed-preview p{margin:0 0 12px;line-height:1.85;color:#273348}
.ed-preview ul,.ed-preview ol{padding-left:22px;margin:0 0 14px}
.ed-preview li{margin:5px 0;line-height:1.75}
.ed-preview blockquote{margin:14px 0;padding:10px 16px;border-left:3px solid var(--accent);
  background:var(--accent-soft);color:#33445c}
.ed-preview table{border-collapse:collapse;width:100%;margin:14px 0;font-size:12.5px}
.ed-preview th,.ed-preview td{border:1px solid var(--line);padding:7px 9px;text-align:left}
.ed-preview code{background:#eef2f7;border-radius:4px;padding:1px 5px;font-size:.92em}
.ed-preview pre{background:#eef2f7;border-radius:8px;padding:12px;overflow:auto}
.ed-preview a{color:var(--accent)}
.ed-preview .footnote{border-top:1px solid var(--line);margin-top:28px;padding-top:10px;
  font-size:12px;color:var(--muted)}
.ed-preview [data-src-start]{cursor:pointer;border-radius:4px;
  transition:background .12s ease, box-shadow .12s ease}
.ed-preview [data-src-start]:hover{background:#f2f7ff}
.ed-preview [data-src-start].src-active{background:#fff8dc;
  box-shadow:inset 3px 0 0 #d5a31d}
.ed-preview .footnote li[data-src-start]{padding:2px 5px;margin-left:-5px}
.ed-preview-head .sync-hint{color:#6b7b90;font-weight:500;font-size:11px}
.ai-sidebar{display:flex;flex-direction:column;min-width:0;min-height:0;
  background:#fff;border-left:1px solid var(--line)}
.ai-head{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;
  padding:10px 13px;border-bottom:1px solid var(--line);flex:0 0 auto}
.ai-head h2{margin:0;font-family:var(--serif);font-size:16px;font-weight:600}
.ai-head .ai-context{display:block;margin-top:2px;color:var(--muted);font-size:10.5px}
.ai-thread{flex:1;min-height:0;overflow:auto;padding:12px;background:#fbfcfe;
  display:flex;flex-direction:column;gap:10px}
.ai-msg{border-radius:10px;padding:9px 11px;font-size:12.5px;line-height:1.65;
  word-break:break-word}
.ai-msg.user{align-self:flex-end;max-width:92%;background:var(--accent);color:#fff;
  border-bottom-right-radius:3px}
.ai-msg.assistant{align-self:stretch;background:#fff;border:1px solid var(--line);
  color:var(--ink);border-bottom-left-radius:3px}
.ai-msg .meta{font-size:10px;letter-spacing:.08em;text-transform:uppercase;
  color:var(--muted);margin-bottom:4px}
.ai-msg.user .meta{color:rgba(255,255,255,.72)}
.ai-msg .diff{max-height:220px;overflow:auto;border:1px solid var(--line);
  border-radius:7px;margin-top:8px;background:#fff;
  font:11px/1.55 ui-monospace,Consolas,monospace}
.ai-msg .diff-line{padding:1px 8px;white-space:pre-wrap;word-break:break-word}
.ai-msg .diff-add{background:#e6ffec;color:#0a5c2b}
.ai-msg .diff-del{background:#ffebe9;color:#8a1c1c}
.ai-msg .diff-meta{background:#f1f5f9;color:#47607a;font-weight:600}
.ai-msg .diff-context{color:#4b5563}
.ai-msg .actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.ai-msg .actions .btn{padding:5px 9px;font-size:11px}
.ai-compose{border-top:1px solid var(--line);padding:10px 12px;background:#fff;flex:0 0 auto}
.ai-compose textarea{width:100%;min-height:62px;max-height:140px;resize:vertical;
  border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit;
  font-size:12.5px;line-height:1.55}
.ai-compose .row{display:flex;justify-content:space-between;align-items:center;
  gap:8px;margin-top:7px}
.ai-status{font-size:11px;color:var(--muted);line-height:1.4}
.ai-head h2{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.ai-live{display:inline-flex;align-items:center;gap:5px;padding:2px 7px;
  border:1px solid #d6e2ee;border-radius:999px;background:var(--accent-soft);
  color:var(--accent);font-size:10.5px;font-weight:600;letter-spacing:0}
.ai-live[hidden]{display:none}
.spinner{display:inline-block;width:10px;height:10px;border:2px solid rgba(31,78,121,.2);
  border-top-color:var(--accent);border-radius:50%;animation:ai-spin .8s linear infinite;
  flex:0 0 auto}
.btn .spinner{border-color:rgba(255,255,255,.35);border-top-color:#fff}
.ai-sidebar.is-busy .ai-head{background:linear-gradient(90deg,#fff,#f5f9ff)}
.ai-sidebar.is-busy .ai-compose textarea{background:#f8fafc;color:var(--muted)}
.ai-thinking-title{font-weight:600;color:var(--ink);margin:2px 0 8px}
.ai-typing{display:flex;align-items:center;gap:4px;margin:0 0 7px}
.ai-typing span{width:5px;height:5px;border-radius:50%;background:var(--accent);
  animation:ai-bounce 1.1s ease-in-out infinite}
.ai-typing span:nth-child(2){animation-delay:.14s}
.ai-typing span:nth-child(3){animation-delay:.28s}
.ai-progress{height:3px;border-radius:999px;background:#e8eef7;overflow:hidden;margin:2px 0 7px}
.ai-progress i{display:block;width:34%;height:100%;border-radius:999px;
  background:linear-gradient(90deg,#7fa6d4,var(--accent));
  animation:ai-progress 1.35s ease-in-out infinite}
.ai-elapsed{font-size:11px;color:var(--muted);line-height:1.5}
@keyframes ai-spin{to{transform:rotate(360deg)}}
@keyframes ai-bounce{0%,80%,100%{transform:translateY(0);opacity:.45}40%{transform:translateY(-3px);opacity:1}}
@keyframes ai-progress{0%{transform:translateX(-120%)}100%{transform:translateX(360%)}}
@media (prefers-reduced-motion:reduce){
  .spinner,.ai-typing span,.ai-progress i{animation:none}
}
@media(max-width:1350px){
  .ed-main{grid-template-columns:260px minmax(0,1fr) minmax(0,1fr);
    grid-template-rows:minmax(0,1fr) 300px}
  .ai-sidebar{grid-column:1/-1;border-left:0;border-top:1px solid var(--line)}
  .ed-main.hide-left{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
  .ed-main.hide-right{grid-template-columns:260px minmax(0,1fr) minmax(0,1fr);
    grid-template-rows:minmax(0,1fr)}
}
@media(max-width:1000px){
  .ed-main{grid-template-columns:260px minmax(0,1fr);grid-template-rows:minmax(0,1fr) auto 300px}
  .ed-preview-pane{grid-column:1/-1}
  .ai-sidebar{grid-column:1/-1}
  .ed-main.hide-left{grid-template-columns:minmax(0,1fr)}
  .ed-main.hide-right{grid-template-columns:260px minmax(0,1fr);
    grid-template-rows:minmax(0,1fr) auto}
}
@media(max-width:900px){
  body{overflow:auto}
  .ed-main{grid-template-columns:1fr;grid-template-rows:45vh auto auto auto}
  .ed-pane{border-right:0;border-bottom:1px solid var(--line)}
  .ed-submission{border-right:0;border-bottom:1px solid var(--line);max-height:45vh}
  .ed-preview{min-height:40vh}
  .ai-sidebar{grid-column:auto}
  .ai-thread{max-height:50vh}
  .ed-main.hide-left,.ed-main.hide-right,.ed-main.hide-left.hide-right{
    grid-template-columns:1fr}
}
"""

_EDITOR_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/favicon.svg?v=20261204b" type="image/svg+xml">
<link rel="icon" href="/favicon.ico?v=20261204b" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=20261204b">
<link rel="manifest" href="/site.webmanifest?v=20261204b">
<meta name="theme-color" content="#0b0b0c">
<meta name="csrf-token" content="__CSRF__">
<title>编辑报告 · __TEACHER_TEXT__</title>
<style>__CSS__</style>
</head>
<body data-teacher="__TEACHER_ATTR__" data-version="__VERSION__" data-auth-mode="__AUTH_MODE__">
<header class="ed-bar">
  <div class="ed-bar-left">
    <a class="ed-back" href="__REVIEW_URL__">← 返回阅读模式</a>
    <span class="ed-title">__TEACHER_TEXT__ · 报告编辑</span>
    <span class="ed-author">署名：__USERNAME__</span>
    <span class="ed-version" id="version-label">当前 v__VERSION__</span>
  </div>
  <div class="ed-actions">
    <button class="btn ghost" id="toggle-left" type="button" aria-pressed="true">资料栏</button>
    <button class="btn ghost" id="toggle-right" type="button" aria-pressed="true">AI 栏</button>
    <a class="btn ghost" href="__VERSIONS_URL__">版本历史</a>
    <a class="btn ghost" href="__SKILL_URL__">下载 Skill</a>
    <button class="btn" id="save-btn" type="button">保存新版本</button>
  </div>
</header>
<main class="ed-main" id="ed-main">
  __SUBMISSION_SIDEBAR__
  <section class="ed-pane">
    <div class="ed-toolbar" role="toolbar" aria-label="Markdown 格式工具">
      <button type="button" data-fmt="h1">H1</button>
      <button type="button" data-fmt="h2">H2</button>
      <button type="button" data-fmt="h3">H3</button>
      <span class="sep"></span>
      <button type="button" data-fmt="bold"><b>B</b></button>
      <button type="button" data-fmt="italic"><i>I</i></button>
      <button type="button" data-fmt="code">代码</button>
      <span class="sep"></span>
      <button type="button" data-fmt="ul">列表</button>
      <button type="button" data-fmt="ol">编号</button>
      <button type="button" data-fmt="quote">引用</button>
      <button type="button" data-fmt="link">链接</button>
      <button type="button" data-fmt="table">表格</button>
      <button type="button" data-fmt="hr">分隔线</button>
    </div>
    <textarea id="editor" spellcheck="false">__REPORT_ESCAPED__</textarea>
    <div class="ed-status">
      <span id="save-status">已加载 v__VERSION__ · 编辑者 __USERNAME__</span>
      <span id="word-count"></span>
    </div>
  </section>
  <section class="ed-preview-pane">
    <div class="ed-preview-head"><span>实时预览</span><span class="sync-hint" id="preview-sync">滚动同步 · 点击段落可定位源码</span></div>
    <div class="ed-preview" id="preview">__PREVIEW_HTML__</div>
  </section>
  <aside class="ai-sidebar" aria-label="AI 协同修改">
    <div class="ai-head">
      <div>
        <h2>AI 协同修改 <span class="ai-live" id="ai-live" hidden><span class="spinner" aria-hidden="true"></span><span id="ai-live-text">生成中</span></span></h2>
        <span class="ai-context">已载入教师 Skill 材料 · 模型：__AI_EDIT_MODEL__ · 修改不会自动保存</span>
      </div>
      <button class="btn ghost small" id="ai-clear" type="button">清空</button>
    </div>
    <div class="ai-thread" id="ai-thread" aria-live="polite">
      <div class="ai-msg assistant">
        <div class="meta">AI</div>
        我会结合该教师的提交说明、论文摘录、分析日志和当前报告进行修改。请描述你希望调整的内容；生成后可以先看差异，再决定是否替换编辑器内容。
      </div>
    </div>
    <div class="ai-compose">
      <textarea id="ai-instruction" placeholder="例如：把“领域前沿与热点问题”压缩到两段，保留所有 [^n] 引用，不要改动教授寄语和附录。"></textarea>
      <div class="row">
        <span class="ai-status" id="ai-status"></span>
        <button class="btn" type="button" id="ai-run">发送</button>
      </div>
    </div>
  </aside>
</main>

<script nonce="__NONCE__">
(function () {
  const $ = (id) => document.getElementById(id);
  const teacher = document.body.dataset.teacher || '';
  const username = __USERNAME_JS__;
  const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const editor = $('editor');
  const preview = $('preview');
  const saveBtn = $('save-btn');
  const saveStatus = $('save-status');
  const wordCount = $('word-count');
  const draftKey = 'cm_report_draft_' + teacher;
  let version = Number(document.body.dataset.version || 0);
  let dirty = false;
  let previewTimer = 0;
  let pendingKind = 'edit';
  let lineTops = [0];
  let anchors = [];
  let activePreviewEl = null;
  let syncOwner = '';
  let syncReleaseTimer = 0;
  let measureTimer = 0;

  function headers() {
    return Object.assign(
      { 'Content-Type': 'application/json' },
      CSRF ? { 'X-CSRF-Token': CSRF } : {}
    );
  }
  async function api(path, options) {
    const res = await fetch(path, options || {});
    let data = {};
    try { data = await res.json(); } catch (err) { /* ignore */ }
    if (!res.ok) {
      const error = new Error((data && data.detail) || ('请求失败 HTTP ' + res.status));
      error.status = res.status;
      error.data = data;
      throw error;
    }
    return data;
  }
  function setStatus(text, cls) {
    saveStatus.textContent = text;
    saveStatus.className = cls || '';
  }
  function updateCount() {
    const chars = editor.value.length;
    wordCount.textContent = chars + ' 字符 · ' + editor.value.split(/\n/).length + ' 行';
  }
  function formatChinaTime(value) {
    if (!value) return '';
    const date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    return date.toLocaleString('zh-CN', {
      timeZone: 'Asia/Shanghai', hour12: false,
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit'
    });
  }
  function markDirty() {
    dirty = true;
    setStatus('有未保存修改', 'warn');
    updateCount();
    localStorage.setItem(draftKey, editor.value);
    schedulePreview();
    scheduleMeasure();
  }
  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(refreshPreview, 350);
  }
  function scheduleMeasure() {
    clearTimeout(measureTimer);
    measureTimer = setTimeout(() => {
      measureSourceLines();
      rebuildAnchors();
    }, 180);
  }
  function measureSourceLines() {
    if (!editor) return;
    const style = getComputedStyle(editor);
    const mirror = document.createElement('div');
    mirror.setAttribute('aria-hidden', 'true');
    Object.assign(mirror.style, {
      position: 'absolute', left: '-100000px', top: '0',
      visibility: 'hidden', pointerEvents: 'none',
      width: editor.clientWidth + 'px', boxSizing: 'border-box',
      margin: '0', border: '0', padding: style.padding,
      font: style.font, fontFamily: style.fontFamily,
      fontSize: style.fontSize, fontWeight: style.fontWeight,
      fontStyle: style.fontStyle, lineHeight: style.lineHeight,
      letterSpacing: style.letterSpacing, whiteSpace: 'pre-wrap',
      overflowWrap: 'break-word', wordBreak: 'break-word'
    });
    const rows = editor.value.split('\n');
    const fragment = document.createDocumentFragment();
    rows.forEach((line) => {
      const row = document.createElement('div');
      row.style.whiteSpace = 'pre-wrap';
      row.style.overflowWrap = 'break-word';
      row.style.wordBreak = 'break-word';
      row.style.minHeight = style.lineHeight;
      row.textContent = line || '\u200b';
      fragment.appendChild(row);
    });
    mirror.appendChild(fragment);
    document.body.appendChild(mirror);
    const tops = Array.from(mirror.children).map((row) => row.offsetTop);
    const base = tops.length ? tops[0] : 0;
    lineTops = tops.map((top) => Math.max(0, top - base));
    if (!lineTops.length) lineTops = [0];
    mirror.remove();
  }
  function currentLineHeight() {
    const value = parseFloat(getComputedStyle(editor).lineHeight);
    return Number.isFinite(value) && value > 0 ? value : 24;
  }
  function lineTopFor(line) {
    if (!lineTops.length) return 0;
    if (line <= 0) return 0;
    const last = lineTops.length - 1;
    if (line >= last) return lineTops[last];
    const base = Math.floor(line);
    return lineTops[base]
      + (line - base) * (lineTops[base + 1] - lineTops[base]);
  }
  function sourceLineAtScroll() {
    if (lineTops.length < 2) return 0;
    const y = Math.max(0, editor.scrollTop);
    if (y <= lineTops[0]) return 0;
    if (y >= lineTops[lineTops.length - 1]) return lineTops.length - 1;
    let low = 0;
    let high = lineTops.length - 1;
    while (low + 1 < high) {
      const mid = (low + high) >> 1;
      if (lineTops[mid] <= y) low = mid;
      else high = mid;
    }
    const span = lineTops[high] - lineTops[low];
    return low + (span > 0 ? (y - lineTops[low]) / span : 0);
  }
  function currentCursorLine() {
    const before = editor.value.slice(0, editor.selectionStart || 0);
    return (before.match(/\n/g) || []).length;
  }
  function offsetForLine(line) {
    if (line <= 0) return 0;
    let offset = 0;
    for (let index = 0; index < line; index += 1) {
      const next = editor.value.indexOf('\n', offset);
      if (next < 0) return editor.value.length;
      offset = next + 1;
    }
    return offset;
  }
  function rebuildAnchors() {
    if (!preview) return;
    const rect = preview.getBoundingClientRect();
    const measured = Array.from(preview.children)
      .filter((el) => el.dataset && el.dataset.srcStart !== undefined)
      .map((el) => ({
        el: el,
        line: Number(el.dataset.srcStart),
        end: Number(el.dataset.srcEnd),
        top: el.getBoundingClientRect().top - rect.top + preview.scrollTop
      }))
      .filter((item) => Number.isFinite(item.line))
      .sort((a, b) => a.top - b.top);
    let lastLine = -1;
    anchors = measured.filter((item) => {
      if (item.line < lastLine) return false;
      lastLine = item.line;
      return true;
    });
    anchors.forEach((item) => {
      if (!item.el.title) item.el.title = '源码第 ' + (item.line + 1) + ' 行';
    });
  }
  function anchorForLine(line) {
    if (!anchors.length) return null;
    let candidate = anchors[0];
    for (const item of anchors) {
      if (item.line <= line) candidate = item;
      else break;
    }
    return candidate;
  }
  function previewTopForLine(line) {
    if (!anchors.length) return 0;
    let previous = null;
    let next = null;
    for (const item of anchors) {
      if (item.line <= line) previous = item;
      else { next = item; break; }
    }
    const max = Math.max(0, preview.scrollHeight - preview.clientHeight);
    if (!next) {
      return previous ? Math.min(previous.top, max) : max;
    }
    if (!previous) return 0;
    const span = next.line - previous.line;
    const ratio = span > 0
      ? Math.max(0, Math.min(1, (line - previous.line) / span)) : 0;
    return previous.top + ratio * (next.top - previous.top);
  }
  function lineForPreviewTop() {
    if (!anchors.length) return 0;
    const y = Math.max(0, preview.scrollTop);
    if (y <= anchors[0].top) return anchors[0].line;
    let previous = anchors[0];
    let next = null;
    for (const item of anchors) {
      if (item.top <= y) previous = item;
      else { next = item; break; }
    }
    if (!next) {
      return Number.isFinite(previous.end) ? previous.end : previous.line;
    }
    const span = next.top - previous.top;
    const ratio = span > 0 ? (y - previous.top) / span : 0;
    return previous.line + ratio * (next.line - previous.line);
  }
  function beginSync(owner) {
    if (syncOwner && syncOwner !== owner) return false;
    syncOwner = owner;
    clearTimeout(syncReleaseTimer);
    syncReleaseTimer = setTimeout(() => { syncOwner = ''; }, 80);
    return true;
  }
  function highlightPreviewAtLine(line) {
    const item = anchorForLine(line);
    if (!item) return;
    if (item.el !== activePreviewEl) {
      if (activePreviewEl) activePreviewEl.classList.remove('src-active');
      activePreviewEl = item.el;
      activePreviewEl.classList.add('src-active');
    }
  }
  function syncPreviewFromSource() {
    if (!beginSync('source')) return;
    const line = sourceLineAtScroll();
    const max = Math.max(0, preview.scrollHeight - preview.clientHeight);
    preview.scrollTop = Math.max(0, Math.min(max, previewTopForLine(line)));
    highlightPreviewAtLine(line);
  }
  function syncSourceFromPreview() {
    if (!beginSync('preview')) return;
    const line = lineForPreviewTop();
    const max = Math.max(0, editor.scrollHeight - editor.clientHeight);
    editor.scrollTop = Math.max(0, Math.min(max, lineTopFor(line)));
    highlightPreviewAtLine(line);
  }
  function syncPreviewToCursor(scrollToPreview) {
    if (!anchors.length) return;
    const line = currentCursorLine();
    const item = anchorForLine(line);
    if (!item) return;
    highlightPreviewAtLine(line);
    if (!scrollToPreview) return;
    if (!beginSync('source')) return;
    const max = Math.max(0, preview.scrollHeight - preview.clientHeight);
    preview.scrollTop = Math.max(0, Math.min(max, item.top - 10));
  }
  async function refreshPreview() {
    if (!editor.value.trim()) {
      preview.innerHTML = '';
      anchors = [];
      return;
    }
    try {
      const data = await api('/api/reports/' + encodeURIComponent(teacher) + '/preview', {
        method: 'POST', headers: headers(),
        body: JSON.stringify({ content: editor.value })
      });
      const previousTop = preview.scrollTop;
      preview.innerHTML = data.html || '';
      preview.scrollTop = previousTop;
      rebuildAnchors();
      syncPreviewToCursor(false);
    } catch (err) {
      preview.innerHTML = '<p style="color:#a12a2a">预览失败：' + esc(err.message) + '</p>';
    }
  }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }
  function wrap(before, after, placeholder) {
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    const selected = editor.value.slice(start, end) || placeholder || '';
    editor.setRangeText(before + selected + after, start, end, 'end');
    editor.focus();
    markDirty();
  }
  function prefixLines(prefix) {
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    const lineStart = editor.value.lastIndexOf('\n', start - 1) + 1;
    const lineEndIdx = editor.value.indexOf('\n', end);
    const lineEnd = lineEndIdx === -1 ? editor.value.length : lineEndIdx;
    const block = editor.value.slice(lineStart, lineEnd);
    const changed = block.split('\n').map((line) => prefix + line).join('\n');
    editor.setRangeText(changed, lineStart, lineEnd, 'end');
    editor.focus();
    markDirty();
  }
  function applyFormat(fmt) {
    if (fmt === 'h1') prefixLines('# ');
    else if (fmt === 'h2') prefixLines('## ');
    else if (fmt === 'h3') prefixLines('### ');
    else if (fmt === 'bold') wrap('**', '**', '加粗文字');
    else if (fmt === 'italic') wrap('*', '*', '斜体文字');
    else if (fmt === 'code') wrap('`', '`', '代码');
    else if (fmt === 'ul') prefixLines('- ');
    else if (fmt === 'ol') prefixLines('1. ');
    else if (fmt === 'quote') prefixLines('> ');
    else if (fmt === 'link') {
      const url = prompt('链接地址', 'https://');
      if (url) wrap('[', '](' + url + ')', '链接文字');
    } else if (fmt === 'table') {
      wrap('', '', '| 列1 | 列2 |\n| --- | --- |\n| 内容 | 内容 |');
    } else if (fmt === 'hr') {
      wrap('\n\n---\n\n', '', '');
    }
  }
  document.querySelectorAll('[data-fmt]').forEach((btn) => {
    btn.addEventListener('click', () => applyFormat(btn.dataset.fmt));
  });
  editor.addEventListener('input', () => {
    markDirty();
    syncPreviewToCursor(false);
  });
  editor.addEventListener('scroll', syncPreviewFromSource, { passive: true });
  preview.addEventListener('scroll', syncSourceFromPreview, { passive: true });
  editor.addEventListener('click', () => syncPreviewToCursor(true));
  editor.addEventListener('keyup', (event) => {
    if (/^(Arrow|Home|End|Page)/.test(event.key)) {
      syncPreviewToCursor(true);
    }
  });
  editor.addEventListener('select', () => syncPreviewToCursor(false));
  preview.addEventListener('click', (event) => {
    if (event.target.closest('a')) return;
    const target = event.target.closest('[data-src-start]');
    if (!target) return;
    const start = Number(target.dataset.srcStart);
    const end = Number(target.dataset.srcEnd);
    if (!Number.isFinite(start)) return;
    const lastLine = Number.isFinite(end) ? end : start;
    const lineStart = offsetForLine(lastLine);
    const newline = editor.value.indexOf('\n', lineStart);
    const endOffset = newline >= 0 ? newline : editor.value.length;
    editor.focus();
    editor.setSelectionRange(offsetForLine(start), endOffset);
    const max = Math.max(0, editor.scrollHeight - editor.clientHeight);
    editor.scrollTop = Math.max(0, Math.min(max, lineTopFor(start) - currentLineHeight()));
    if (beginSync('preview')) highlightPreviewAtLine(start);
  });
  editor.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault();
      save();
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'b') {
      event.preventDefault();
      applyFormat('bold');
    }
  });
  window.addEventListener('beforeunload', (event) => {
    if (!dirty) return;
    event.preventDefault();
    event.returnValue = '';
  });

  async function save() {
    if (!editor.value.trim()) {
      setStatus('报告内容不能为空', 'warn');
      return;
    }
    const message = prompt(
      '修改说明（将记录为“' + username + '”的版本；可留空）', ''
    );
    if (message === null) return;
    saveBtn.disabled = true;
    setStatus('保存中…');
    try {
      const data = await api('/api/reports/' + encodeURIComponent(teacher) + '/versions', {
        method: 'POST', headers: headers(),
        body: JSON.stringify({
          content: editor.value,
          message: message,
          base_version: version,
          kind: pendingKind
        })
      });
      version = Number(data.version || version);
      dirty = false;
      pendingKind = 'edit';
      localStorage.removeItem(draftKey);
      $('version-label').textContent = '当前 v' + version;
      setStatus('已保存为 v' + version + ' · ' + formatChinaTime(data.created_at), 'ok');
    } catch (err) {
      if (err.status === 409) {
        setStatus('保存冲突：报告已被其他人更新，请刷新页面后重试', 'warn');
        alert(err.message);
      } else {
        setStatus('保存失败：' + err.message, 'warn');
      }
    } finally {
      saveBtn.disabled = false;
    }
  }
  saveBtn.addEventListener('click', save);

  const savedDraft = localStorage.getItem(draftKey);
  if (savedDraft && savedDraft !== editor.value) {
    if (confirm('发现未保存的本地草稿，是否恢复？')) {
      editor.value = savedDraft;
      dirty = true;
      setStatus('已恢复本地草稿（尚未保存为版本）', 'warn');
      schedulePreview();
    }
  }
  updateCount();

  const edMain = $('ed-main');
  const toggleLeft = $('toggle-left');
  const toggleRight = $('toggle-right');
  function setSidebar(which, visible) {
    edMain.classList.toggle('hide-' + which, !visible);
    const button = which === 'left' ? toggleLeft : toggleRight;
    button.setAttribute('aria-pressed', visible ? 'true' : 'false');
    button.textContent = visible
      ? (which === 'left' ? '资料栏' : 'AI 栏')
      : (which === 'left' ? '展开资料' : '展开 AI');
  }
  toggleLeft.addEventListener('click', () => {
    setSidebar('left', edMain.classList.contains('hide-left'));
  });
  toggleRight.addEventListener('click', () => {
    setSidebar('right', edMain.classList.contains('hide-right'));
  });
  document.querySelectorAll('.sub-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('.sub-tab').forEach((item) => {
        item.classList.toggle('active', item === tab);
        item.setAttribute('aria-selected', item === tab ? 'true' : 'false');
      });
      const target = tab.dataset.subTab;
      $('sub-submission').hidden = target !== 'submission';
      $('sub-refs').hidden = target !== 'refs';
    });
  });

  measureSourceLines();
  rebuildAnchors();
  syncPreviewToCursor(false);
  window.addEventListener('resize', scheduleMeasure);
  if (window.ResizeObserver) {
    const layoutObserver = new ResizeObserver(scheduleMeasure);
    layoutObserver.observe(editor);
    layoutObserver.observe(preview);
  }

  const thread = $('ai-thread');
  const instructionInput = $('ai-instruction');
  const aiStatus = $('ai-status');
  const aiRun = $('ai-run');
  const aiClear = $('ai-clear');
  const aiLive = $('ai-live');
  const aiLiveText = $('ai-live-text');
  const aiSidebar = document.querySelector('.ai-sidebar');
  const aiHistory = [];
  let aiBusy = false;

  function scrollThread() {
    thread.scrollTop = thread.scrollHeight;
  }
  function appendMessage(role, text) {
    const message = document.createElement('div');
    message.className = 'ai-msg ' + role;
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = role === 'user' ? '你' : 'AI';
    const body = document.createElement('div');
    body.textContent = text;
    message.appendChild(meta);
    message.appendChild(body);
    thread.appendChild(message);
    scrollThread();
    return message;
  }
  function setAiBusy(busy) {
    aiBusy = busy;
    aiRun.disabled = busy;
    aiClear.disabled = busy;
    aiSidebar.classList.toggle('is-busy', busy);
    aiSidebar.setAttribute('aria-busy', busy ? 'true' : 'false');
    aiLive.hidden = !busy;
    if (busy) {
      aiRun.innerHTML = '<span class="spinner" aria-hidden="true"></span>生成中…';
      aiLiveText.textContent = '生成中 · 0s';
    } else {
      aiRun.textContent = '发送';
      aiLiveText.textContent = '';
    }
  }
  function appendAiThinking() {
    const message = document.createElement('div');
    message.className = 'ai-msg assistant ai-thinking';
    message.setAttribute('role', 'status');
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = 'AI · 正在生成';
    const title = document.createElement('div');
    title.className = 'ai-thinking-title';
    title.textContent = '正在结合教师 Skill 材料分析并生成修改稿…';
    const typing = document.createElement('div');
    typing.className = 'ai-typing';
    typing.setAttribute('aria-hidden', 'true');
    for (let index = 0; index < 3; index += 1) {
      typing.appendChild(document.createElement('span'));
    }
    const progress = document.createElement('div');
    progress.className = 'ai-progress';
    progress.setAttribute('aria-hidden', 'true');
    progress.appendChild(document.createElement('i'));
    const elapsed = document.createElement('div');
    elapsed.className = 'ai-elapsed';
    elapsed.textContent = '已用时 0 秒 · 通常需要 10–60 秒';
    message.appendChild(meta);
    message.appendChild(title);
    message.appendChild(typing);
    message.appendChild(progress);
    message.appendChild(elapsed);
    thread.appendChild(message);
    scrollThread();

    const started = Date.now();
    const tick = () => {
      const seconds = Math.max(0, Math.floor((Date.now() - started) / 1000));
      elapsed.textContent = '已用时 ' + seconds + ' 秒'
        + (seconds >= 20 ? ' · 模型仍在生成，请耐心等待' : ' · 通常需要 10–60 秒');
      aiLiveText.textContent = '生成中 · ' + seconds + 's';
      if (seconds >= 45) {
        title.textContent = '报告较长，模型仍在处理中…';
      } else if (seconds >= 15) {
        title.textContent = '正在生成完整修改稿，请稍候…';
      }
    };
    tick();
    const timer = setInterval(tick, 1000);
    return { message: message, timer: timer, started: started };
  }
  function finishAiThinking(state) {
    clearInterval(state.timer);
    state.message.remove();
    return Math.max(0, Math.round((Date.now() - state.started) / 1000));
  }
  function renderDiff(container, text) {
    container.textContent = '';
    const lines = String(text || '').split('\n');
    if (!text) {
      const empty = document.createElement('div');
      empty.className = 'diff-line diff-context';
      empty.textContent = '（没有差异）';
      container.appendChild(empty);
      return;
    }
    lines.forEach((line) => {
      const row = document.createElement('div');
      row.className = 'diff-line';
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {
        row.classList.add('diff-meta');
      } else if (line.startsWith('+')) {
        row.classList.add('diff-add');
      } else if (line.startsWith('-')) {
        row.classList.add('diff-del');
      } else {
        row.classList.add('diff-context');
      }
      row.textContent = line || ' ';
      container.appendChild(row);
    });
  }
  function appendAiResult(data, elapsedSeconds) {
    const message = document.createElement('div');
    message.className = 'ai-msg assistant';
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = 'AI · 修改建议';
    const body = document.createElement('div');
    body.textContent = '已生成完整修改稿（用时 ' + elapsedSeconds + ' 秒）。'
      + (data.usage
        ? ' 本月 AI 额度：' + data.usage.used
          + (data.usage.quota ? '/' + data.usage.quota : '（不限）') + '。'
        : '')
      + '请检查下面的差异；采用后还需要点击“保存新版本”。';
    const diff = document.createElement('div');
    diff.className = 'diff';
    renderDiff(diff, data.diff);
    const actions = document.createElement('div');
    actions.className = 'actions';
    const apply = document.createElement('button');
    apply.type = 'button';
    apply.className = 'btn small';
    apply.textContent = '采用并替换编辑器内容';
    apply.addEventListener('click', () => {
      editor.value = data.content || editor.value;
      pendingKind = 'ai';
      markDirty();
      setStatus('已采用 AI 建议，尚未保存为版本', 'warn');
      refreshPreview();
      apply.disabled = true;
      apply.textContent = '已采用';
    });
    actions.appendChild(apply);
    message.appendChild(meta);
    message.appendChild(body);
    message.appendChild(diff);
    message.appendChild(actions);
    thread.appendChild(message);
    scrollThread();
  }
  async function sendAi() {
    const instruction = (instructionInput.value || '').trim();
    if (!instruction || aiBusy) return;
    setAiBusy(true);
    aiStatus.textContent = 'AI 正在结合 Skill 材料生成修改稿…';
    appendMessage('user', instruction);
    aiHistory.push({ role: 'user', content: instruction });
    instructionInput.value = '';
    const thinking = appendAiThinking();
    try {
      const data = await api('/api/reports/' + encodeURIComponent(teacher) + '/ai-edit', {
        method: 'POST', headers: headers(),
        body: JSON.stringify({
          content: editor.value,
          instruction: instruction,
          history: aiHistory.slice(-10)
        })
      });
      const elapsedSeconds = finishAiThinking(thinking);
      appendAiResult(data, elapsedSeconds);
      aiHistory.push({
        role: 'assistant',
        content: '已生成修改建议，尚未自动保存。'
      });
      aiStatus.textContent = '已生成建议（用时 ' + elapsedSeconds
        + ' 秒），请检查差异后决定是否采用。';
    } catch (err) {
      const elapsedSeconds = finishAiThinking(thinking);
      appendMessage(
        'assistant',
        '生成失败（等待 ' + elapsedSeconds + ' 秒）：' + err.message
      );
      aiStatus.textContent = '生成失败（用时 ' + elapsedSeconds + ' 秒）：' + err.message;
    } finally {
      setAiBusy(false);
    }
  }
  aiRun.addEventListener('click', sendAi);
  instructionInput.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault();
      sendAi();
    }
  });
  aiClear.addEventListener('click', () => {
    if (aiBusy) return;
    if (!confirm('清空当前 AI 对话？')) return;
    thread.innerHTML = '';
    aiHistory.length = 0;
    aiStatus.textContent = '';
    appendMessage('assistant', '对话已清空。请描述你希望如何修改当前报告。');
  });
})();
</script>
</body>
</html>
"""


def _editor_left_sidebar_html(teacher: str, root: Path) -> str:
    """编辑器左侧：教师提交内容与参考文章（只显示可信标题）。"""
    try:
        submission = load_submission(teacher, root)
    except Exception:
        submission = {}

    def norm(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or ""))

    from .report_writer import _strip_internal_notes

    profile = _strip_internal_notes(str(submission.get("profile") or ""))
    requirements = _strip_internal_notes(
        str(submission.get("requirements_text") or "")
    )
    message = _strip_internal_notes(
        str(submission.get("teacher_message") or "")
    )
    blocks: list[str] = []
    if profile:
        blocks.append(
            '<section class="sub-block"><h3>个人简介 / 研究方向</h3>'
            f"{_markdown_report_html(profile)}</section>"
        )
    if requirements and norm(requirements) not in norm(profile):
        blocks.append(
            '<section class="sub-block"><h3>提交要求 / 说明</h3>'
            f"{_markdown_report_html(requirements)}</section>"
        )
    if message and norm(message) not in norm(profile) and norm(message) not in norm(requirements):
        blocks.append(
            '<section class="sub-block"><h3>导师寄语（原文）</h3>'
            f"{_markdown_report_html(message)}</section>"
        )
    if not blocks:
        blocks.append(
            '<div class="sub-empty">该教师没有提交额外的自述或要求文本。</div>'
        )

    publications: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for item in submission.get("publications") or []:
        if not isinstance(item, dict):
            continue
        title = normalize_title_text(item.get("title"))
        key = title.lower() or str(item.get("doi") or "").lower()
        if not key or key in seen_titles:
            continue
        seen_titles.add(key)
        publications.append(item)
    if not publications:
        for item in submission.get("supplemented_publications") or []:
            if isinstance(item, dict):
                publications.append(item)

    ref_rows: list[str] = []
    for item in publications[:40]:
        raw_title = normalize_title_text(item.get("title"))
        title_html = _esc(raw_title) if raw_title and not is_weak_title(raw_title) else (
            '<span class="muted">标题待补充</span>'
        )
        doi = str(item.get("doi") or "").strip()
        url = str(item.get("url") or "").strip()
        if doi:
            url = f"https://doi.org/{doi}"
        if url.startswith(("http://", "https://")):
            title_html = (
                f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">'
                f"{title_html}</a>"
            )
        year = str(item.get("publish_date") or "").strip()
        venue = str(item.get("venue") or "").strip()
        meta_bits = [bit for bit in (year, venue) if bit]
        meta = " · ".join(meta_bits)
        ref_rows.append(
            "<li><div class=\"ref-title\">"
            + title_html
            + "</div>"
            + (f'<div class="ref-meta">{_esc(meta)}</div>' if meta else "")
            + "</li>"
        )
    refs_html = (
        '<ol class="ref-list">' + "".join(ref_rows) + "</ol>"
        if ref_rows
        else '<div class="sub-empty">暂无可用的参考文章记录。</div>'
    )
    source = str(submission.get("source") or "").strip()
    captured = str(submission.get("captured_at") or "").strip()
    captured_label = format_china_time(captured, fallback="") if captured else ""
    meta_line = " · ".join(bit for bit in (source, captured_label) if bit)
    return f"""
<aside class="ed-submission" id="ed-submission" aria-label="教师提交与参考文章">
  <div class="sub-head">
    <div class="sub-tabs" role="tablist">
      <button type="button" class="sub-tab active" data-sub-tab="submission" role="tab" aria-selected="true">教师提交</button>
      <button type="button" class="sub-tab" data-sub-tab="refs" role="tab" aria-selected="false">参考文章（{len(publications)}）</button>
    </div>
  </div>
  <div class="sub-body" id="sub-submission" role="tabpanel">
    {f'<p class="sub-meta">{_esc(meta_line)}</p>' if meta_line else ''}
    {''.join(blocks)}
    <p class="sub-note">以下内容来自教师提交材料，仅作编辑参考。</p>
  </div>
  <div class="sub-body" id="sub-refs" role="tabpanel" hidden>
    <p class="sub-note">标题优先使用修复后的元数据；无法确认的占位标题会标记为“标题待补充”。</p>
    {refs_html}
  </div>
</aside>
"""


def _editor_page(
    teacher: str,
    content: str,
    *,
    username: str,
    version: int,
    csrf: str,
    nonce: str,
    auth_mode: str,
    sidebar_html: str = "",
) -> str:
    teacher_url = quote(teacher)
    html_text = _EDITOR_HTML
    replacements = {
        "__CSS__": _EDITOR_CSS,
        "__SUBMISSION_SIDEBAR__": sidebar_html,
        "__CSRF__": html.escape(csrf, quote=True),
        "__NONCE__": html.escape(nonce, quote=True),
        "__AUTH_MODE__": html.escape(auth_mode, quote=True),
        "__TEACHER_TEXT__": html.escape(teacher),
        "__TEACHER_ATTR__": html.escape(teacher, quote=True),
        "__TEACHER_URL__": teacher_url,
        "__USERNAME__": html.escape(username),
        "__USERNAME_JS__": json.dumps(username, ensure_ascii=False),
        "__VERSION__": str(int(version)),
        "__REPORT_ESCAPED__": html.escape(content),
        "__PREVIEW_HTML__": _markdown_preview_html(content),
        "__REVIEW_URL__": f"/review/{teacher_url}",
        "__VERSIONS_URL__": f"/report/{teacher_url}/versions",
        "__SKILL_URL__": f"/api/teachers/{teacher_url}/skill",
        "__AI_EDIT_MODEL__": html.escape(
            os.getenv("LLM_MODEL_FRONT", "").strip()
            or os.getenv("LLM_MODEL", "").strip()
            or "未配置"
        ),
    }
    for placeholder, value in replacements.items():
        html_text = html_text.replace(placeholder, value)
    return html_text


def _versions_content_html(
    teacher: str, versions: list[dict[str, Any]], latest_version: int
) -> str:
    teacher_url = quote(teacher)
    rows = []
    for item in versions:
        version = int(item.get("version") or 0)
        kind = str(item.get("kind") or "edit")
        kind_label = {
            "initial": "初始",
            "edit": "编辑",
            "ai": "AI 协同",
            "restore": "恢复",
            "suggestion": "建议",
        }.get(kind, kind)
        rows.append(
            "<tr>"
            f"<td><b>v{version}</b></td>"
            f"<td>{html.escape(_short_time(item.get('created_at')))}</td>"
            f"<td>{html.escape(str(item.get('author') or ''))}</td>"
            f"<td>{html.escape(kind_label)}</td>"
            f"<td>{html.escape(str(item.get('message') or '—'))}</td>"
            f"<td>{int(item.get('chars') or 0)}</td>"
            '<td><div class="actions">'
            f'<button class="btn ghost small view-version" data-version="{version}" type="button">查看</button>'
            f'<button class="btn ghost small diff-version" data-version="{version}" type="button">与当前对比</button>'
            f'<button class="btn ghost small restore-version" data-version="{version}" type="button">恢复为新版本</button>'
            "</div></td></tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="empty">暂无版本</td></tr>')
    return f"""
<section class="card">
  <div class="home-head" style="margin-bottom:8px">
    <div><h2>版本历史</h2><p>所有保存均为追加式版本；恢复旧版本会生成新版本，不删除历史。</p></div>
    <a class="btn" href="/report/{teacher_url}/edit">返回编辑器</a>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>版本</th><th>时间</th><th>作者</th><th>类型</th><th>说明</th><th>字符</th><th>操作</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
  <p class="muted" style="margin-top:10px">当前版本：v{int(latest_version)}。作者由登录账号强制署名。</p>
</section>
<section class="card" id="version-panel" hidden style="margin-top:16px">
  <div class="home-head" style="margin-bottom:8px">
    <h2 id="version-panel-title">版本内容</h2>
    <button class="btn ghost small" type="button" id="version-close">关闭</button>
  </div>
  <div id="version-diff" class="diff" style="display:none"></div>
  <div id="version-content" class="report-body" style="display:none"></div>
</section>
<script nonce="__NONCE__">
(function () {{
  const teacher = {json.dumps(teacher, ensure_ascii=False)};
  const latest = {int(latest_version)};
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {{}}).content || '';
  const panel = document.getElementById('version-panel');
  const title = document.getElementById('version-panel-title');
  const diffEl = document.getElementById('version-diff');
  const contentEl = document.getElementById('version-content');
  function headers() {{ return csrf ? {{ 'X-CSRF-Token': csrf }} : {{}}; }}
  async function api(path, options) {{
    const res = await fetch(path, options || {{}});
    let data = {{}};
    try {{ data = await res.json(); }} catch (err) {{}}
    if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    return data;
  }}
  function renderDiff(container, text) {{
    container.textContent = '';
    const lines = String(text || '').split('\\n');
    if (!text) {{
      const empty = document.createElement('div');
      empty.className = 'diff-line diff-context';
      empty.textContent = '（没有差异）';
      container.appendChild(empty);
      return;
    }}
    lines.forEach((line) => {{
      const row = document.createElement('div');
      row.className = 'diff-line';
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {{
        row.classList.add('diff-meta');
      }} else if (line.startsWith('+')) {{
        row.classList.add('diff-add');
      }} else if (line.startsWith('-')) {{
        row.classList.add('diff-del');
      }} else {{
        row.classList.add('diff-context');
      }}
      row.textContent = line || ' ';
      container.appendChild(row);
    }});
  }}
  document.querySelectorAll('.view-version').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      try {{
        const data = await api('/api/reports/' + encodeURIComponent(teacher) +
          '/versions/' + btn.dataset.version);
        title.textContent = 'v' + btn.dataset.version + ' 内容';
        diffEl.style.display = 'none';
        contentEl.style.display = 'block';
        contentEl.innerHTML = data.html || '';
        panel.hidden = false;
        panel.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }} catch (err) {{ alert('读取失败：' + err.message); }}
    }});
  }});
  document.querySelectorAll('.diff-version').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const v = Number(btn.dataset.version);
      try {{
        const data = await api('/api/reports/' + encodeURIComponent(teacher) +
          '/versions/diff?from_version=' + v + '&to_version=' + latest,
          {{ headers: headers() }});
        title.textContent = 'v' + v + ' → v' + latest + ' 差异';
        contentEl.style.display = 'none';
        diffEl.style.display = 'block';
        renderDiff(diffEl, data.diff);
        panel.hidden = false;
        panel.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }} catch (err) {{ alert('对比失败：' + err.message); }}
    }});
  }});
  document.querySelectorAll('.restore-version').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const v = Number(btn.dataset.version);
      const message = prompt('恢复 v' + v + ' 将生成一个新版本。填写说明（可留空）', '');
      if (message === null) return;
      try {{
        await api('/api/reports/' + encodeURIComponent(teacher) +
          '/versions/' + v + '/restore', {{
          method: 'POST', headers: Object.assign(
            {{ 'Content-Type': 'application/json' }}, headers()
          ), body: JSON.stringify({{ message: message }})
        }});
        location.reload();
      }} catch (err) {{ alert('恢复失败：' + err.message); }}
    }});
  }});
  document.getElementById('version-close').addEventListener('click', () => {{
    panel.hidden = true;
  }});
}})();
</script>
"""


def _users_content_html(users: list[dict[str, Any]]) -> str:
    rows = []
    for user in users:
        if user.get("review_only"):
            role = "只读审核员"
        elif user.get("can_edit"):
            role = "审核编辑"
        else:
            role = {"admin": "管理员", "user": "用户"}.get(
                user.get("role") or "", user.get("role") or ""
            )
        status = "禁用" if user.get("disabled") else "正常"
        actions = []
        if user.get("disabled"):
            actions.append(
                f'<button class="btn ghost small user-enable" data-username="{html.escape(user["username"], quote=True)}" type="button">启用</button>'
            )
        else:
            actions.append(
                f'<button class="btn ghost small user-disable" data-username="{html.escape(user["username"], quote=True)}" type="button">禁用</button>'
            )
        actions.append(
            f'<button class="btn ghost small user-reset" data-username="{html.escape(user["username"], quote=True)}" type="button">重置密码</button>'
        )
        actions.append(
            f'<button class="btn danger small user-delete" data-username="{html.escape(user["username"], quote=True)}" type="button">删除</button>'
        )
        editable = (
            "是（管理员）"
            if user.get("role") == "admin"
            else ("是" if user.get("can_edit") else "否")
        )
        rows.append(
            "<tr>"
            f"<td class=\"teacher\">{html.escape(user.get('username') or '')}</td>"
            f"<td>{html.escape(role)}</td>"
            f"<td>{editable}</td>"
            f"<td>{html.escape(status)}</td>"
            f"<td class=\"muted\">{html.escape(_short_time(user.get('created_at')))}</td>"
            f"<td><div class=\"actions\">{''.join(actions)}</div></td>"
            "</tr>"
        )
    return f"""
<div class="actions" style="margin-bottom:14px">
  <a class="btn ghost small" href="/admin/activity">查看提交更改与 AI 额度</a>
</div>
<div class="upload-grid" style="align-items:start">
  <section class="card">
    <h2>新建审核用户</h2>
    <div class="sub">审核编辑可以登录、直接修改报告、使用 AI 协同编辑、查看和恢复版本，并下载 Skill。管理员拥有全部权限。</div>
    <form id="user-form">
      <div class="field"><label for="new-username">用户名</label><input id="new-username" type="text" maxlength="64" placeholder="例如：reviewer2" required></div>
      <div class="field"><label for="new-password">初始密码</label><input id="new-password" type="password" maxlength="1024" placeholder="至少 12 个字符" required></div>
      <div class="field"><label for="new-role">角色</label>
        <select id="new-role">
          <option value="editor" selected>审核编辑（可修改报告）</option>
          <option value="admin">管理员</option>
        </select>
      </div>
      <div class="form-actions"><button class="btn" type="submit">创建用户</button><span class="muted" id="user-hint"></span></div>
    </form>
  </section>
  <section class="card">
    <h2>账号说明</h2>
    <div class="sub">系统不开放自助注册。每个审核编辑使用自己的账号登录，所有保存版本都会强制记录其用户名。</div>
    <div class="info-stack">
      <div class="info-item"><span class="info-index">01</span><div><h3>独立登录</h3><p>每个审核用户有自己的密码；管理员可随时禁用、重置密码或删除账号。</p></div></div>
      <div class="info-item"><span class="info-index">02</span><div><h3>强制署名</h3><p>保存报告时作者取自当前会话，客户端无法伪造。</p></div></div>
      <div class="info-item"><span class="info-index">03</span><div><h3>只读审核</h3><p>共享审核密码账号仍为阅读模式，只能查看与提交审核意见。</p></div></div>
    </div>
  </section>
</div>

<div class="section-head"><h2>现有账号</h2><span class="hint" id="users-hint">共 {len(users)} 个</span></div>
<div class="table-wrap">
  <table>
    <thead><tr><th>用户名</th><th>角色</th><th>可编辑</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead>
    <tbody id="users-body">{''.join(rows) if rows else '<tr><td colspan="6" class="empty">暂无账号</td></tr>'}</tbody>
  </table>
</div>
<script nonce="__NONCE__">
(function () {{
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {{}}).content || '';
  function headers() {{ return Object.assign(
    {{ 'Content-Type': 'application/json' }}, csrf ? {{ 'X-CSRF-Token': csrf }} : {{}}
  ); }}
  async function api(path, options) {{
    const res = await fetch(path, options || {{}});
    let data = {{}};
    try {{ data = await res.json(); }} catch (err) {{}}
    if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    return data;
  }}
  const form = document.getElementById('user-form');
  form.addEventListener('submit', async (event) => {{
    event.preventDefault();
    const username = document.getElementById('new-username').value.trim();
    const password = document.getElementById('new-password').value;
    const role = document.getElementById('new-role').value;
    document.getElementById('user-hint').textContent = '创建中…';
    try {{
      await api('/api/admin/users', {{
        method: 'POST', headers: headers(),
        body: JSON.stringify({{ username: username, password: password, role: role }})
      }});
      location.reload();
    }} catch (err) {{
      document.getElementById('user-hint').textContent = '失败：' + err.message;
    }}
  }});
  async function post(path, body) {{
    return api(path, {{ method: 'POST', headers: headers(), body: JSON.stringify(body || {{}}) }});
  }}
  document.querySelectorAll('.user-disable, .user-enable').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const username = btn.dataset.username;
      const disabled = btn.classList.contains('user-disable');
      if (!confirm((disabled ? '禁用 ' : '启用 ') + username + '？')) return;
      try {{
        await post('/api/admin/users/' + encodeURIComponent(username) + '/disabled', {{ disabled: disabled }});
        location.reload();
      }} catch (err) {{ alert('操作失败：' + err.message); }}
    }});
  }});
  document.querySelectorAll('.user-reset').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const username = btn.dataset.username;
      const password = prompt('为 ' + username + ' 设置新密码（至少 12 个字符）', '');
      if (!password) return;
      try {{
        await post('/api/admin/users/' + encodeURIComponent(username) + '/password', {{ password: password }});
        alert('密码已更新，并撤销该账号全部会话。');
      }} catch (err) {{ alert('重置失败：' + err.message); }}
    }});
  }});
  document.querySelectorAll('.user-delete').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const username = btn.dataset.username;
      const typed = prompt('删除账号 ' + username + ' 不可恢复。输入用户名确认：');
      if (typed !== username) return;
      try {{
        await api('/api/admin/users/' + encodeURIComponent(username), {{
          method: 'DELETE', headers: headers()
        }});
        location.reload();
      }} catch (err) {{ alert('删除失败：' + err.message); }}
    }});
  }});
}})();
</script>
"""


def _admin_activity_content_html(
    users: list[dict[str, Any]],
    versions: list[dict[str, Any]],
    version_summary: dict[str, dict[str, Any]],
    comment_summary: dict[str, dict[str, Any]],
    usage_summary: dict[str, dict[str, Any]],
    recent_usage: list[dict[str, Any]],
    *,
    monthly_quota: int,
    ai_model: str,
) -> str:
    month_label = datetime.now(CHINA_TZ).strftime("%Y 年 %m 月")

    def lookup(summary: dict[str, dict[str, Any]], username: str) -> dict[str, Any]:
        direct = summary.get(username)
        if direct is not None:
            return direct
        lowered = username.lower()
        for key, value in summary.items():
            if str(key).lower() == lowered:
                return value
        return {}

    user_rows: list[str] = []
    for user in users:
        username = str(user.get("username") or "")
        if user.get("review_only"):
            role = "只读审核员"
        elif user.get("can_edit"):
            role = "审核编辑"
        else:
            role = {"admin": "管理员", "user": "用户"}.get(
                user.get("role") or "", user.get("role") or ""
            )
        edits = lookup(version_summary, username)
        comments = lookup(comment_summary, username)
        usage = lookup(usage_summary, username)
        used = int(usage.get("requests") or 0)
        tokens = int(usage.get("total_tokens") or 0)
        if monthly_quota:
            ratio = min(100.0, used * 100.0 / monthly_quota)
            level = "full" if used >= monthly_quota else ("warn" if ratio >= 80 else "")
            quota_html = (
                f'<div class="quota-cell"><b>{used}</b> / {monthly_quota}'
                f'<div class="quota-bar"><i class="{level}" style="width:{ratio:.1f}%"></i></div>'
                f'<div class="muted">剩余 {max(0, monthly_quota - used)} 次</div></div>'
            )
        else:
            quota_html = (
                f'<div class="quota-cell"><b>{used}</b> 次'
                '<div class="muted">不限额度</div></div>'
            )
        disabled = " · 已禁用" if user.get("disabled") else ""
        user_rows.append(
            "<tr>"
            f'<td><div class="teacher">{html.escape(username)}</div>'
            f'<div class="muted">{html.escape(disabled.lstrip(" ·"))}</div></td>'
            f"<td>{html.escape(role)}</td>"
            f'<td>{int(edits.get("versions") or 0)} 个版本'
            f'<div class="muted">涉及 {int(edits.get("teachers") or 0)} 位导师</div></td>'
            f'<td>{int(comments.get("comments") or 0)} 条</td>'
            f"<td>{quota_html}</td>"
            f'<td class="muted">{_short_time(usage.get("last_at"))}'
            f'<div>{tokens:,} tokens</div></td>'
            "</tr>"
        )

    version_rows: list[str] = []
    kind_labels = {
        "initial": "初始", "edit": "人工编辑", "ai": "AI 协同",
        "restore": "版本恢复", "suggestion": "修改建议",
    }
    for item in versions:
        teacher = str(item.get("teacher") or "")
        version = int(item.get("version") or 0)
        kind = str(item.get("kind") or "edit")
        message = str(item.get("message") or "—")
        if len(message) > 90:
            message = message[:90] + "…"
        version_rows.append(
            "<tr>"
            f'<td class="muted">{_short_time(item.get("created_at"))}</td>'
            f'<td><span class="teacher">{html.escape(str(item.get("author") or ""))}</span></td>'
            f"<td>{html.escape(teacher)}</td>"
            f"<td>v{version}</td>"
            f"<td>{html.escape(kind_labels.get(kind, kind))}</td>"
            f'<td class="muted">{html.escape(message)}</td>'
            f'<td><a class="btn ghost small" href="/report/{quote(teacher)}/versions">查看版本</a></td>'
            "</tr>"
        )
    if not version_rows:
        version_rows.append(
            '<tr><td colspan="7" class="empty">还没有报告修改记录</td></tr>'
        )

    ai_rows: list[str] = []
    for item in recent_usage:
        status = str(item.get("status") or "")
        badge = (
            '<span class="badge ok">成功</span>'
            if status == "success"
            else '<span class="badge no">失败</span>'
        )
        error = str(item.get("error") or "")
        if len(error) > 100:
            error = error[:100] + "…"
        duration = int(item.get("duration_ms") or 0) / 1000.0
        ai_rows.append(
            "<tr>"
            f'<td class="muted">{_short_time(item.get("created_at"))}</td>'
            f'<td>{html.escape(str(item.get("username") or ""))}</td>'
            f"<td>{html.escape(str(item.get('teacher') or '—'))}</td>"
            f'<td><span class="model-pill">{html.escape(str(item.get("model") or "—"))}</span></td>'
            f"<td>{badge}</td>"
            f'<td class="muted">{duration:.1f}s</td>'
            f'<td class="muted">{int(item.get("total_tokens") or 0):,}</td>'
            f'<td class="muted">{html.escape(error or "—")}</td>'
            "</tr>"
        )
    if not ai_rows:
        ai_rows.append(
            '<tr><td colspan="8" class="empty">本月还没有 AI 协同修改记录</td></tr>'
        )

    total_versions = sum(
        int(item.get("versions") or 0) for item in version_summary.values()
    )
    total_ai = sum(
        int(item.get("requests") or 0) for item in usage_summary.values()
    )
    total_tokens = sum(
        int(item.get("total_tokens") or 0) for item in usage_summary.values()
    )
    active_ai_users = sum(
        1 for item in usage_summary.values() if int(item.get("requests") or 0) > 0
    )
    quota_text = f"{monthly_quota} 次/月" if monthly_quota else "不限"
    model_is_luna = "luna" in ai_model.lower()

    return f"""
<div class="admin-stats">
  <div class="admin-stat"><div class="label">账号</div><div class="value">{len(users)}</div><div class="sub">{active_ai_users} 个账号本月使用过 AI</div></div>
  <div class="admin-stat"><div class="label">报告版本</div><div class="value">{total_versions}</div><div class="sub">全部教师累计</div></div>
  <div class="admin-stat"><div class="label">AI 协同修改</div><div class="value">{total_ai}</div><div class="sub">{month_label} · 北京时间</div></div>
  <div class="admin-stat"><div class="label">本月 Tokens</div><div class="value">{total_tokens:,}</div><div class="sub">成功与失败调用合计</div></div>
</div>

<div class="audit-note">
  人工 AI 协同修改（编辑器右侧对话栏）固定使用前置高性价比模型
  <span class="model-pill">{html.escape(ai_model or "未配置")}</span>
  {('· 已确认是 Luna' if model_is_luna else '· 当前配置不是 Luna，请检查 LLM_MODEL_FRONT')}。
  每位用户额度：<b>{quota_text}</b>，按北京时间自然月统计；额度由
  <code>CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA</code> 控制，设为 0 表示不限。
</div>

<div class="section-head"><h2>用户提交与 AI 额度</h2><span class="hint">{month_label} · 北京时间</span></div>
<div class="table-wrap">
  <table>
    <thead><tr><th>用户</th><th>角色</th><th>报告修改</th><th>审核意见</th><th>本月 AI 修改额度</th><th>最近 AI 使用</th></tr></thead>
    <tbody>{''.join(user_rows) if user_rows else '<tr><td colspan="6" class="empty">暂无账号</td></tr>'}</tbody>
  </table>
</div>

<div class="section-head"><h2>最近的提交更改</h2><span class="hint">最近 {len(versions)} 条版本记录</span></div>
<div class="table-wrap">
  <table>
    <thead><tr><th>时间（北京时间）</th><th>用户</th><th>导师</th><th>版本</th><th>类型</th><th>说明</th><th>操作</th></tr></thead>
    <tbody>{''.join(version_rows)}</tbody>
  </table>
</div>

<div class="section-head"><h2>AI 使用明细</h2><span class="hint">最近 {len(recent_usage)} 次调用</span></div>
<div class="table-wrap">
  <table>
    <thead><tr><th>时间（北京时间）</th><th>用户</th><th>导师</th><th>模型</th><th>状态</th><th>耗时</th><th>Tokens</th><th>错误</th></tr></thead>
    <tbody>{''.join(ai_rows)}</tbody>
  </table>
</div>
"""


def _ensure_versions_current(
    settings: Settings, teacher: str
) -> tuple[str, dict[str, Any]]:
    """读取当前报告并确保版本库追上文件内容。"""
    target = _artifact_path(
        settings.workspace, teacher, f"{teacher}{REPORT_SUFFIX}"
    )
    if not target.is_file():
        raise HTTPException(status_code=404, detail="报告尚未生成")
    content = target.read_text(encoding="utf-8", errors="replace")
    latest = settings.versions.latest(teacher)
    if latest is None:
        latest = settings.versions.ensure_initialized(
            teacher, content, author="system"
        )
    elif str(latest.get("content") or "") != content:
        latest = settings.versions.save(
            teacher,
            content,
            author="system",
            message="报告文件已更新",
            kind="edit",
            parent_version=int(latest.get("version") or 0),
        )
    return content, latest


def _report_page(teacher: str, text: str) -> str:
    body = _markdown_report_html(text)
    teacher_url = quote(teacher)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/favicon.svg?v=20261204b" type="image/svg+xml">
<link rel="icon" href="/favicon.ico?v=20261204b" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=20261204b">
<link rel="manifest" href="/site.webmanifest?v=20261204b">
<meta name="theme-color" content="#0b0b0c">
<title>导师学术画像报告（官方版）</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<div class="read-progress" aria-hidden="true"></div>
<header>
  <a href="/">← 返回首页</a>
  <a href="/home/{teacher_url}">个人主页（非官方）</a>
  <a href="/dashboard/{teacher_url}">数据看板</a>
  <a href="/report/{teacher_url}/download">下载 Markdown</a>
  <a href="https://github.com/Srusru6/Check-Mentor-finnal" target="_blank" rel="noopener">GitHub</a>
  <h1>导师学术画像报告</h1>
  <p class="report-teacher">{html.escape(teacher_display_name(teacher, "Chinese"))}</p>
</header>
<main class="report-body">{body}</main>
</body>
</html>"""


_REVIEW_CSS = """
:root{--ink:#14203a;--muted:#64708a;--line:#e4e9f2;--bg:#f4f6fb;--card:#fff;
--accent:#3056d3;--green:#0e9f8a;--warm:#d98324;--danger:#c93c4b;
--radius:16px;--shadow:0 10px 30px rgba(20,32,58,.07)}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.65;
font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header.top{background:#fff;border-bottom:1px solid var(--line);color:var(--ink);
padding:28px clamp(18px,5vw,56px) 26px}
header.top .nav{display:flex;gap:16px;flex-wrap:wrap;align-items:center;font-size:13px}
header.top .nav a{color:var(--muted)}
header.top .nav a:hover{color:var(--accent)}
header.top h1{margin:12px 0 4px;font-size:clamp(24px,3.4vw,36px);font-family:Georgia,"Noto Serif SC",serif}
header.top p{margin:0;color:var(--muted);font-size:13.5px}
main{max-width:1600px;margin:0 auto;padding:24px clamp(14px,3vw,34px) 54px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
box-shadow:var(--shadow)}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;
font-size:11px;font-weight:800;white-space:nowrap}
.badge.ok{background:#e6f7f3;color:#0b7f6f}
.badge.miss{background:#fde9ec;color:#a52332}
.badge.info{background:#eef2ff;color:#3353c7}
.badge.warm{background:#fdf1e2;color:#a46210}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:10px 17px;
border-radius:10px;border:0;background:var(--accent);color:#fff;font:inherit;font-weight:700;
cursor:pointer;transition:.15s ease}
.btn:hover{filter:brightness(1.08)}.btn:disabled{opacity:.55;cursor:not-allowed}
.btn.ghost{background:#eef2ff;color:#2c4bb3}
.btn.small{padding:7px 12px;font-size:12.5px;border-radius:8px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;margin-bottom:16px}
.kpi{padding:16px 18px;background:#fff;border:1px solid var(--line);border-radius:14px;
box-shadow:var(--shadow)}
.kpi .label{font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-weight:800}
.kpi .value{font-size:28px;font-weight:800;line-height:1.2;margin-top:4px;white-space:nowrap}
.kpi .sub{font-size:12px;color:var(--muted);margin-top:2px}
.action{display:flex;gap:18px;justify-content:space-between;align-items:center;flex-wrap:wrap;
padding:18px 20px;margin-bottom:16px}
.action h2{margin:0 0 2px;font-size:18px}
.action p{margin:0;color:var(--muted);font-size:12.5px;max-width:620px}
.controls{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.controls label{font-size:12.5px;color:var(--muted);font-weight:700;display:flex;gap:7px;align-items:center}
select{border:1px solid var(--line);border-radius:9px;padding:8px 10px;font:inherit;background:#fff;color:var(--ink)}
.check{display:flex;gap:7px;align-items:center;color:var(--muted);font-size:12.5px;white-space:nowrap}
.status{font-size:12.5px;color:var(--muted);min-width:120px}
.status.error{color:var(--danger);font-weight:700}.status.ok{color:var(--green);font-weight:700}
.alerts{display:grid;gap:10px;margin-bottom:16px}
.alert{padding:12px 16px;border-radius:12px;font-size:13px;border:1px solid transparent}
.alert b{display:block;margin-bottom:2px}
.alert.warn{background:#fff8eb;border-color:#f2dfbd;color:#7a4e0d}
.alert.info{background:#f2f6ff;border-color:#dbe5ff;color:#29418f}
.alert p{margin:2px 0 0;color:inherit;opacity:.9}
.review-grid{display:grid;grid-template-columns:.92fr 1.08fr;gap:16px;align-items:start}
.review-collapse-bar{display:flex;gap:8px;justify-content:flex-end;margin:0 0 10px;flex-wrap:wrap}
.review-grid.hide-left,.review-grid.hide-right{grid-template-columns:minmax(0,1fr)}
.review-grid.hide-left .pane.left,.review-grid.hide-right .pane.right{display:none}
.pane{padding:0;overflow:hidden;display:flex;flex-direction:column;max-height:calc(100vh - 130px)}
.pane-head{display:flex;justify-content:space-between;align-items:center;gap:10px;
padding:15px 18px;border-bottom:1px solid var(--line);background:#fbfcff;position:sticky;top:0;z-index:2}
.pane-head h2{margin:0;font-size:17px}
.pane-body{padding:16px 18px 24px;overflow:auto}
.meta-line{font-size:12px;color:var(--muted);margin-bottom:12px;word-break:break-word}
.block{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:12px;background:#fff}
.block>summary{cursor:pointer;font-weight:800;font-size:13.5px;color:var(--ink)}
.block .prose{margin-top:8px;font-size:13px;white-space:pre-wrap;word-break:break-word}
.teacher-voice{border:1px solid rgba(48,86,211,.18);border-left:4px solid var(--accent);
border-radius:0 12px 12px 0;background:#f5f8ff;padding:14px 16px;margin-top:12px}
.teacher-voice .label{font-size:11px;letter-spacing:.1em;text-transform:uppercase;
color:var(--accent);font-weight:800;margin-bottom:7px}
.teacher-voice .prose{font-size:13.5px;line-height:1.85;color:#2b3852;white-space:pre-wrap;
word-break:break-word}
.teacher-voice.message{background:#f3fbf8;border-left-color:var(--green);
border-color:rgba(14,159,138,.18)}
.teacher-voice.message .label{color:#0b7f6f}
.submission-hint{font-size:11.5px;color:var(--muted);line-height:1.6;margin:0 0 10px}
.req{padding:10px 0 8px;border-bottom:1px dashed var(--line)}
.req:last-child{border-bottom:0}
.req-head{display:flex;gap:10px;align-items:flex-start}
.req-text{flex:1;font-size:13px;word-break:break-word}
.req-score{font-size:11.5px;color:var(--muted);font-weight:800;white-space:nowrap}
.track{height:5px;border-radius:999px;background:#edf0f7;overflow:hidden;margin:7px 0 4px}
.fill{display:block;height:100%;border-radius:999px;background:var(--green)}
.fill.low{background:var(--danger)}.fill.mid{background:var(--warm)}
.terms{font-size:11px;color:var(--muted);word-break:break-word}
.pub{border:1px solid var(--line);border-radius:12px;padding:13px 14px;margin-top:10px}
.pub.miss{border-color:#f3cfd5;background:#fffafb}
.pub.supplement{border-color:#f0d9b5;background:#fffaf0}
.supplement-block{border-color:#f0d9b5}
.supplement-note{background:#fff8eb;color:#7a4e0d}
.pub-head{display:flex;gap:10px;justify-content:space-between;align-items:flex-start}
.pub-head h3{margin:0;font-size:14px;line-height:1.45;word-break:break-word}
.pub-meta{font-size:11.5px;color:var(--muted);margin-top:5px}
.pub-links{display:flex;gap:10px;flex-wrap:wrap;margin-top:6px;font-size:11.5px}
.note{margin-top:8px;padding:8px 10px;border-radius:9px;background:#f7f9ff;font-size:12px;
color:#33415c;word-break:break-word}
.note b{color:var(--accent)}
.file-list{margin:8px 0 0;padding-left:18px;font-size:12px;color:var(--muted);word-break:break-all}
.empty{padding:32px 18px;text-align:center;color:var(--muted);font-size:13.5px}
.report-body{padding:20px 22px 30px;font-size:14px}
.report-body h1{font-size:24px;border-bottom:2px solid var(--line);padding-bottom:8px;margin-top:0}
.report-body h2{font-size:19px;margin-top:28px}
.report-body h3{font-size:15.5px;margin-top:20px}
.report-body table{border-collapse:collapse;width:100%;margin:12px 0;font-size:12.5px}
.report-body th,.report-body td{border:1px solid var(--line);padding:7px 9px;text-align:left}
.report-body blockquote{margin:12px 0;padding:8px 14px;border-left:4px solid var(--accent);background:#f7f9ff}
.report-body code{background:#f1f4fa;padding:1px 5px;border-radius:4px}
.report-body img{max-width:100%}
.extra{margin:0 20px 24px;padding:12px 14px;border:1px solid var(--line);border-radius:11px;background:#fbfcff;font-size:12.5px}
.extra summary{cursor:pointer;font-weight:800}
.extra ul{margin:8px 0 0;padding-left:18px;word-break:break-all}
.caveat{margin-top:12px;font-size:11.5px;color:var(--muted)}
body[data-reviewer="1"] section.action{display:none}
.comments{margin-top:18px}
.comments h2{margin:0 0 6px;font-size:19px}
.comment{padding:12px 0;border-bottom:1px solid var(--line)}
.comment:last-child{border-bottom:0}
.comment-meta{font-size:12px;color:var(--muted);margin-bottom:4px}
.comment-body{font-size:13.5px;line-height:1.7;word-break:break-word}
.comment-form{margin-top:14px;display:grid;gap:12px}
.comment-form .row{display:flex;gap:12px;flex-wrap:wrap}
.comment-form .row>*{flex:1;min-width:170px}
.comment-form .field{display:grid;gap:6px}
.comment-form label{font-size:12.5px;color:var(--muted);font-weight:700}
.comment-form input[type=text],.comment-form textarea{border:1px solid var(--line);
border-radius:10px;padding:10px 12px;font:inherit;background:#fff;color:var(--ink);width:100%}
.comment-form textarea{min-height:110px;resize:vertical}
.comment-form .form-actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.comment-status{font-size:12.5px;color:var(--muted)}
.change-list{display:grid;gap:12px;margin-top:12px}
.change{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:#fbfcff}
.change-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.change-meta{font-size:12px;color:var(--muted);word-break:break-word}
.change-body{margin-top:8px;display:grid;gap:8px}
.change-block{border-radius:9px;padding:8px 10px;font-size:13px;word-break:break-word}
.change-block b{display:block;font-size:11.5px;color:var(--muted);margin-bottom:2px}
.change-block.old{background:#fdf1f2;border:1px solid #f3cfd5}
.change-block.new{background:#eefaf6;border:1px solid #cdeee4}
.change-text{white-space:pre-wrap}
.change-reason,.change-review{font-size:12px;color:var(--muted);word-break:break-word}
.change-actions{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
.change-hint{font-size:11.5px;color:var(--muted)}
.raw-report{margin-top:12px}
.raw-report summary{cursor:pointer;font-weight:700;font-size:13px}
.raw-report-text{width:100%;min-height:180px;margin-top:8px;border:1px solid var(--line);
border-radius:10px;padding:10px;font:12px/1.6 ui-monospace,Consolas,monospace;
background:#fbfcff;color:var(--ink);resize:vertical}
.files h2 .badge{margin-left:8px;vertical-align:middle}
.files h3{margin:22px 0 8px;font-size:15px}
.files-table{box-shadow:none;margin-top:8px}
.files-table th,.files-table td{padding:9px 12px;font-size:12.5px}
.file-path{font-family:ui-monospace,Consolas,monospace;word-break:break-all}
.upload-group{margin-top:10px;border:1px solid var(--line);border-radius:11px;
padding:10px 12px;background:#fbfcff}
.upload-group summary{cursor:pointer;font-weight:700;font-size:13px}
.upload-group .files-table{margin-top:8px}
.notice-inline{padding:10px 13px;border-radius:10px;background:#fff8eb;
color:#8a5a12;font-size:12.5px;margin-top:10px}
@media(max-width:1000px){
  .review-grid{grid-template-columns:1fr}
  .pane{max-height:none}
}
"""

_REVIEW_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/favicon.svg?v=20261204b" type="image/svg+xml">
<link rel="icon" href="/favicon.ico?v=20261204b" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=20261204b">
<link rel="manifest" href="/site.webmanifest?v=20261204b">
<meta name="theme-color" content="#0b0b0c">
<meta name="csrf-token" content="__CSRF__">
<title>__PAGE_TITLE__</title>
<style>__CSS__</style>
</head>
<body data-teacher="__TEACHER_ATTR__" data-auth-mode="__AUTH_MODE__" data-reviewer="__IS_REVIEWER__">
<header class="top">
  <div class="nav">
    <a href="/">← 返回首页</a>
    <a href="/review">审核列表</a>
    <a href="__HOMEPAGE_URL__">个人主页（非官方）</a>
    <a href="__DASHBOARD_URL__">数据看板</a>
    <a href="__REPORT_URL__">查看官方报告</a>
    <a href="__DOWNLOAD_URL__">下载 Markdown</a>
    __EDIT_LINKS__
    <a href="https://github.com/Srusru6/Check-Mentor-finnal" target="_blank" rel="noopener">GitHub</a>
  </div>
  <h1>提交内容 × 生成报告 <span class="badge info">阅读模式</span></h1>
  <p>__REVIEW_HINT__</p>
</header>
<main>
  __CONTENT__
</main>
<script nonce="__NONCE__">
(function () {
  const $ = (id) => document.getElementById(id);
  const teacher = document.body.dataset.teacher || '';
  const AUTH_MODE = document.body.dataset.authMode || 'off';
  const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const btn = $('regen-btn');
  const status = $('regen-status');
  const params = new URLSearchParams(location.search);
  const queryToken = params.get('token');
  if (queryToken) sessionStorage.setItem('cm_token', queryToken);
  const token = AUTH_MODE === 'token'
    ? (queryToken || sessionStorage.getItem('cm_token') || '') : '';
  const headers = Object.assign(
    {},
    token ? { 'Authorization': 'Bearer ' + token } : {},
    AUTH_MODE === 'session' ? { 'X-CSRF-Token': CSRF } : {}
  );
  if (AUTH_MODE === 'token' && token) {
    document.querySelectorAll('a[href^="/"]').forEach((link) => {
      const href = link.getAttribute('href') || '';
      if (!href || href.indexOf('token=') >= 0) return;
      link.setAttribute('href', href + (href.indexOf('?') >= 0 ? '&' : '?')
        + 'token=' + encodeURIComponent(token));
    });
  }
  const labels = { queued: '排队中…', running: '正在重新生成…', success: '生成完成', failed: '生成失败' };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function setStatus(text, kind) {
    status.textContent = text;
    status.className = 'status' + (kind ? ' ' + kind : '');
  }
  async function detailOf(res) {
    try {
      const data = await res.json();
      if (data && data.detail) {
        return typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      }
    } catch (err) { /* ignore */ }
    return '请求失败（HTTP ' + res.status + '）';
  }

  if (btn) btn.addEventListener('click', async () => {
    if (btn.disabled) return;
    btn.disabled = true;
    setStatus('提交任务…');
    const body = new FormData();
    body.append('test_mode', $('test-mode').checked ? 'true' : 'false');
    body.append('language', $('language').value);
    let res;
    try {
      res = await fetch('/api/teachers/' + encodeURIComponent(teacher) + '/generate', {
        method: 'POST', body: body, headers: headers
      });
    } catch (err) {
      setStatus('网络错误：' + err.message, 'error');
      btn.disabled = false;
      return;
    }
    if (!res.ok) {
      if (res.status === 401 && AUTH_MODE === 'session') {
        location.href = '/login?next=' + encodeURIComponent(location.pathname);
        return;
      }
      setStatus(await detailOf(res), 'error');
      btn.disabled = false;
      return;
    }
    const job = await res.json();
    setStatus(labels[job.status] || job.status);
    for (let attempt = 0; attempt < 900; attempt += 1) {
      await sleep(2000);
      try {
        const poll = await fetch('/api/jobs/' + encodeURIComponent(job.id), { headers: headers });
        if (!poll.ok) {
          if (poll.status === 401 && AUTH_MODE === 'session') {
            location.href = '/login?next=' + encodeURIComponent(location.pathname);
            return;
          }
          setStatus(await detailOf(poll), 'error');
          btn.disabled = false;
          return;
        }
        const data = await poll.json();
        setStatus(labels[data.status] || data.status);
        if (data.status === 'success') {
          setStatus('生成完成，正在刷新…', 'ok');
          setTimeout(() => location.reload(), 700);
          return;
        }
        if (data.status === 'failed') {
          setStatus('生成失败：' + (data.error || '未知错误'), 'error');
          btn.disabled = false;
          return;
        }
      } catch (err) {
        setStatus('查询任务失败：' + err.message, 'error');
        btn.disabled = false;
        return;
      }
    }
    setStatus('任务超时，请稍后刷新任务列表', 'error');
    btn.disabled = false;
  });

  const commentForm = $('comment-form');
  if (commentForm) {
    commentForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const authorInput = $('comment-author');
      const bodyInput = $('comment-body');
      const statusEl = $('comment-status');
      const submit = $('comment-submit');
      const author = (authorInput ? authorInput.value : '').trim();
      const body = (bodyInput ? bodyInput.value : '').trim();
      if (!body) {
        statusEl.textContent = '请填写审核意见';
        return;
      }
      submit.disabled = true;
      statusEl.textContent = '提交中…';
      try {
        const res = await fetch(
          '/api/reviews/' + encodeURIComponent(teacher) + '/comments',
          {
            method: 'POST',
            headers: Object.assign({ 'Content-Type': 'application/json' }, headers),
            body: JSON.stringify({ author: author, comment: body })
          }
        );
        if (!res.ok) {
          let detail = '提交失败（HTTP ' + res.status + '）';
          try {
            const data = await res.json();
            if (data && data.detail) {
              detail = typeof data.detail === 'string'
                ? data.detail : JSON.stringify(data.detail);
            }
          } catch (err) { /* ignore */ }
          statusEl.textContent = detail;
          submit.disabled = false;
          return;
        }
        statusEl.textContent = '已提交，正在刷新…';
        setTimeout(() => location.reload(), 500);
      } catch (err) {
        statusEl.textContent = '网络错误：' + err.message;
        submit.disabled = false;
      }
    });
  }

  const changeForm = $('change-form');
  if (changeForm) {
    const modeSelect = $('change-mode');
    const oldField = $('change-old-field');
    const syncChangeMode = () => {
      oldField.hidden = modeSelect.value !== 'replace';
    };
    modeSelect.addEventListener('change', syncChangeMode);
    syncChangeMode();
    changeForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const statusEl = $('change-status');
      const submit = $('change-submit');
      const mode = modeSelect.value;
      const author = ($('change-author').value || '').trim();
      const newText = ($('change-new-text').value || '').trim();
      const oldText = mode === 'replace'
        ? ($('change-old-text').value || '').trim() : '';
      const reason = ($('change-reason').value || '').trim();
      if (!newText) {
        statusEl.textContent = '请填写修改内容';
        return;
      }
      if (mode === 'replace' && !oldText) {
        statusEl.textContent = '请填写报告中的原文';
        return;
      }
      submit.disabled = true;
      statusEl.textContent = '提交中…';
      try {
        const res = await fetch(
          '/api/reviews/' + encodeURIComponent(teacher) + '/changes',
          {
            method: 'POST',
            headers: Object.assign({ 'Content-Type': 'application/json' }, headers),
            body: JSON.stringify({
              author: author, mode: mode, old_text: oldText,
              new_text: newText, reason: reason
            })
          }
        );
        if (!res.ok) {
          statusEl.textContent = await detailOf(res);
          submit.disabled = false;
          return;
        }
        statusEl.textContent = '已提交，等待管理员审核…';
        setTimeout(() => location.reload(), 500);
      } catch (err) {
        statusEl.textContent = '网络错误：' + err.message;
        submit.disabled = false;
      }
    });
  }

  const changesSection = $('changes');
  if (changesSection) {
    changesSection.addEventListener('click', async (event) => {
      const applyBtn = event.target.closest('.change-apply');
      const rejectBtn = event.target.closest('.change-reject');
      if (!applyBtn && !rejectBtn) return;
      const btn = applyBtn || rejectBtn;
      const changeId = btn.getAttribute('data-change-id');
      let note = '';
      if (applyBtn) {
        if (!confirm('通过并应用该修改？报告文件将被更新。')) return;
      } else {
        note = prompt('拒绝原因（可选）：');
        if (note === null) return;
      }
      btn.disabled = true;
      try {
        const res = await fetch(
          '/api/reviews/changes/' + encodeURIComponent(changeId)
            + (applyBtn ? '/apply' : '/reject'),
          {
            method: 'POST',
            headers: Object.assign({ 'Content-Type': 'application/json' }, headers),
            body: JSON.stringify({ note: note })
          }
        );
        if (!res.ok) {
          alert(await detailOf(res));
          btn.disabled = false;
          return;
        }
        location.reload();
      } catch (err) {
        alert('网络错误：' + err.message);
        btn.disabled = false;
      }
    });
  }

  const reviewGrid = document.querySelector('.review-grid');
  if (reviewGrid) {
    const collapseButtons = Array.from(
      document.querySelectorAll('[data-collapse]')
    );
    function syncCollapse() {
      const hideLeft = reviewGrid.classList.contains('hide-left');
      const hideRight = reviewGrid.classList.contains('hide-right');
      collapseButtons.forEach((button) => {
        const side = button.getAttribute('data-collapse');
        if (side === 'left') {
          button.textContent = hideLeft ? '展开左侧' : '收起左侧';
        } else if (side === 'right') {
          button.textContent = hideRight ? '展开右侧' : '收起右侧';
        }
      });
    }
    collapseButtons.forEach((button) => {
      button.addEventListener('click', () => {
        const side = button.getAttribute('data-collapse');
        if (side === 'all') {
          reviewGrid.classList.remove('hide-left', 'hide-right');
        } else if (side === 'left') {
          reviewGrid.classList.toggle('hide-left');
        } else if (side === 'right') {
          reviewGrid.classList.toggle('hide-right');
        }
        syncCollapse();
      });
    });
    syncCollapse();
  }
})();
</script>
</body>
</html>"""


def _esc(value: Any) -> str:
    return html.escape(str(value or ""))


def _nl2br(value: Any) -> str:
    return _esc(value).replace("\n", "<br>")


def _pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{round(value * 100)}%"


def _keywords_text(
    terms: Any, *, limit: int = 5, max_chars: int = 32
) -> str:
    """把命中关键词格式化为可读文本，过长短语截断显示。"""
    values: list[str] = []
    for term in list(terms or [])[:limit]:
        text = str(term or "").strip()
        if not text:
            continue
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + "…"
        values.append(text)
    return "、".join(values)


def _short_time(value: Any) -> str:
    return format_china_time(value)


def _review_requirement(item: dict[str, Any]) -> str:
    ratio = float(item.get("coverage") or 0)
    if item.get("covered"):
        level = ""
    else:
        level = "low" if ratio < 0.3 else "mid"
    badge = (
        '<span class="badge ok">已覆盖</span>'
        if item.get("covered")
        else '<span class="badge miss">可能遗漏</span>'
    )
    matched = _keywords_text(item.get("matched_terms"))
    return (
        '<div class="req"><div class="req-head"><div class="req-text">'
        f'{_esc(item.get("text"))}</div>{badge}'
        f'<span class="req-score">{_pct(ratio)}</span></div>'
        f'<div class="track"><span class="fill {level}" style="width:{max(2, round(ratio * 100))}%"></span></div>'
        f'<div class="terms">命中关键词：{_esc(matched) if matched else "无"}</div></div>'
    )


def _review_publication(pub: dict[str, Any]) -> str:
    covered = bool(pub.get("covered"))
    supplemented = bool(pub.get("supplemented"))
    badges = [
        (
            f'<span class="badge ok">已覆盖 · {_esc(pub.get("match"))}</span>'
            if covered
            else '<span class="badge miss">可能未覆盖</span>'
        )
    ]
    if supplemented:
        badges.append('<span class="badge warm">自动补充</span>')
    badge = "".join(badges)
    roles = {"main": "代表作", "ref1": "领域参考", "cited": "项目候选"}
    role = (
        "自动补充"
        if supplemented
        else roles.get(str(pub.get("role") or "main"), str(pub.get("role") or ""))
    )
    meta_parts = [
        str(pub.get("venue") or "").strip(),
        str(pub.get("publish_date") or "").strip(),
        role,
    ]
    meta = " · ".join(part for part in meta_parts if part)
    links: list[str] = []
    doi = str(pub.get("doi") or "").strip()
    if doi:
        href = html.escape(f"https://doi.org/{doi}", quote=True)
        links.append(f'<a href="{href}" target="_blank" rel="noopener">DOI: {_esc(doi)}</a>')
    url = str(pub.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        links.append(
            f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">原文链接</a>'
        )
    authors = [str(item) for item in pub.get("authors") or [] if str(item).strip()]
    authors_html = ""
    if authors:
        shown = "、".join(authors[:3])
        if len(authors) > 3:
            shown += " 等"
        authors_html = f'<div class="pub-meta">作者：{_esc(shown)}</div>'
    notes = ""
    if pub.get("importance"):
        notes += f'<div class="note"><b>教师说明：</b>{_nl2br(pub.get("importance"))}</div>'
    if pub.get("notes"):
        notes += f'<div class="note"><b>备注：</b>{_nl2br(pub.get("notes"))}</div>'
    if supplemented:
        status = str(pub.get("supplement_status") or "").strip()
        status_label = {
            "pdf": "已下载开放获取全文",
            "abstract": "未获取全文，使用公开摘要",
        }.get(status, "公开记录")
        source = str(pub.get("supplement_source") or "public_catalog").strip()
        if source == "submission":
            source_text = (
                "教师提交清单中的论文，系统自动下载补齐；"
                "请核对全文与提交记录是否一致。"
            )
        else:
            source_text = (
                f"来自公开数据库（{_esc(source)}），非教师提交；"
                "请核对作者身份、论文归属与相关性。"
            )
        notes += (
            '<div class="note supplement-note"><b>自动补充：</b>'
            f"{source_text}（{_esc(status_label)}）</div>"
        )
    coverage = ""
    if not covered:
        coverage = (
            f'<div class="terms">标题关键词覆盖：{_pct(pub.get("coverage"))}'
            + (
                f'（{_esc(_keywords_text(pub.get("matched_terms")))}）'
                if pub.get("matched_terms")
                else ""
            )
            + "</div>"
        )
    classes = "pub"
    if supplemented:
        classes += " supplement"
    if not covered:
        classes += " miss"
    return (
        f'<div class="{classes}">'
        f'<div class="pub-head"><h3>{_esc(pub.get("title") or "（无标题）")}</h3>{badge}</div>'
        f'<div class="pub-meta">{_esc(meta)}</div>{authors_html}'
        f'<div class="pub-links">{"".join(links)}</div>{notes}{coverage}</div>'
    )


def _review_content(data: dict[str, Any]) -> str:
    stats = data.get("stats") or {}
    submission = data.get("submission") or {}
    checks = data.get("checks") or {}
    report = data.get("report") or {}
    teacher = data.get("teacher") or ""

    kpis = [
        (
            "报告状态",
            "已生成" if report.get("exists") else "未生成",
            f'{stats.get("report_chars") or 0} 字 · {stats.get("report_sections") or 0} 个章节',
        ),
        (
            "提交论文覆盖",
            _pct(stats.get("publication_coverage")),
            f'{stats.get("covered_publications") or 0} / {stats.get("submitted_publications") or 0} 篇在报告中出现',
        ),
        (
            "要求条目覆盖",
            _pct(stats.get("requirement_coverage")),
            f'{stats.get("covered_requirements") or 0} / {stats.get("requirement_lines") or 0} 条命中',
        ),
        (
            "提交快照",
            "已保存" if submission.get("available") else "历史数据",
            f'{stats.get("submission_files") or 0} 个文件 · {_short_time(submission.get("captured_at"))}',
        ),
        (
            "自动补充论文",
            str(stats.get("supplemented_publications") or 0),
            (
                (
                    f'目标补足至 {stats.get("supplement_target")} 篇 · 自动下载入库'
                    if stats.get("supplement_target")
                    else "自动下载入库 · 请核对"
                )
                if stats.get("supplemented_publications")
                else "未触发"
            ),
        ),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="label">{_esc(label)}</div>'
        f'<div class="value">{_esc(value)}</div><div class="sub">{_esc(sub)}</div></div>'
        for label, value, sub in kpis
    )

    alerts: list[str] = []
    if not report.get("exists"):
        alerts.append(
            '<div class="alert info"><b>尚未生成报告</b>'
            "<p>可使用上方按钮，基于已入库数据直接生成。</p></div>"
        )
    if not submission.get("available"):
        alerts.append(
            '<div class="alert info"><b>未找到原始提交快照</b>'
            f'<p>{_esc(submission.get("notes"))}</p></div>'
        )
    missing_reqs = checks.get("missing_requirements") or []
    if missing_reqs:
        titles = "；".join(item.get("text", "")[:70] for item in missing_reqs[:3])
        alerts.append(
            f'<div class="alert warn"><b>{len(missing_reqs)} 条教师要求可能未充分进入报告</b>'
            f"<p>{_esc(titles)}</p></div>"
        )
    missing_pubs = checks.get("missing_publications") or []
    if missing_pubs:
        titles = "；".join(
            (item.get("title") or item.get("doi") or "无标题")[:70]
            for item in missing_pubs[:5]
        )
        alerts.append(
            f'<div class="alert warn"><b>{len(missing_pubs)} 篇提交论文可能未在报告中出现</b>'
            f"<p>{_esc(titles)}</p></div>"
        )
    supplemented = checks.get("supplemented_publications") or []
    if supplemented:
        target = stats.get("supplement_target") or 0
        target_text = f"（目标补足至 {target} 篇）" if target else ""
        alerts.append(
            f'<div class="alert info"><b>已自动补充 {len(supplemented)} 篇论文{target_text}</b>'
            "<p>教师提交论文不足，系统自动下载并入库了补充论文。"
            "补充来源可能是教师提交清单中未成功入库的论文，或公开发表记录中的最新论文。"
            "它们以“自动补充”标记单独列出，请核对作者身份、论文归属与相关性。</p></div>"
        )

    origin_badge = (
        '<span class="badge ok">原始提交快照</span>'
        if submission.get("available")
        else '<span class="badge warm">历史数据</span>'
    )
    submission_meta = " · ".join(
        part for part in (
            str(submission.get("teacher") or teacher),
            str(submission.get("institute") or ""),
            f"来源：{submission.get('source')}" if submission.get("source") else "",
            f"保存于 {_short_time(submission.get('captured_at'))}"
            if submission.get("captured_at") else "",
        ) if part
    )
    profile_text = str(submission.get("profile") or "").strip()
    profile_html = ""
    if profile_text:
        profile_html = (
            '<div class="teacher-voice"><div class="label">教师自述 / 研究方向</div>'
            f'<div class="prose">{_nl2br(profile_text)}</div></div>'
        )
    teacher_message = str(submission.get("teacher_message") or "").strip()
    message_html = ""
    if teacher_message and teacher_message not in profile_text:
        message_html = (
            '<div class="teacher-voice message"><div class="label">导师寄语</div>'
            f'<div class="prose">{_nl2br(teacher_message)}</div></div>'
        )
    requirements = checks.get("requirements") or []
    details_open = " open" if not (profile_text or teacher_message) else ""
    if requirements:
        requirements_html = (
            f'<details class="block"{details_open}><summary>教师要求覆盖明细（'
            f"{len(requirements)} 条）</summary>"
            + "".join(_review_requirement(item) for item in requirements)
            + "</details>"
        )
    elif profile_text or teacher_message:
        requirements_html = ""
    else:
        requirements_html = (
            '<div class="block"><b>教师要求</b>'
            '<div class="prose">未提交教师要求。</div></div>'
        )
    publications = checks.get("publications") or []
    publications_html = (
        f'<div class="block"><b>提交论文（{len(publications)} 篇）</b>'
        + "".join(_review_publication(pub) for pub in publications)
        + "</div>"
        if publications
        else '<div class="block"><b>提交论文</b><div class="prose">未解析到论文条目。</div></div>'
    )
    supplemented = checks.get("supplemented_publications") or []
    supplements_html = ""
    if supplemented:
        supplements_html = (
            f'<div class="block supplement-block"><b>自动补充论文（{len(supplemented)} 篇）</b>'
            '<div class="caveat">教师提交论文少于目标篇数时，系统自动下载并入库补充论文；'
            "来源可能是教师提交清单中未成功入库的论文，或公开发表记录中的最新论文。"
            "请核对作者身份、论文归属与相关性。</div>"
            + "".join(_review_publication(pub) for pub in supplemented)
            + "</div>"
        )
    files = submission.get("files") or []
    files_html = ""
    if files:
        items = "".join(f"<li>{_esc(item)}</li>" for item in files[:100])
        more = f"<li>… 共 {len(files)} 个文件</li>" if len(files) > 100 else ""
        files_html = (
            f'<details class="block"><summary>提交文件清单（{len(files)}）</summary>'
            f'<ul class="file-list">{items}{more}</ul></details>'
        )
    snapshot_notes = (
        f'<div class="alert info" style="margin-top:12px">{_esc(submission.get("notes"))}</div>'
        if submission.get("notes") and submission.get("available") else ""
    )

    if report.get("exists"):
        report_html = (
            f'<div class="meta-line">更新于 {_esc(_short_time(report.get("updated_at")))}'
            f' · {report.get("chars") or 0} 字</div>'
            f'<article class="report-body">{report.get("html") or ""}</article>'
        )
    else:
        report_html = (
            '<div class="empty"><b>尚未生成报告</b><br>'
            "使用上方“一键生成报告”按钮开始分析。</div>"
        )
    extras = checks.get("extra_dois") or []
    extras_html = ""
    if extras:
        items = "".join(
            f'<li><a href="https://doi.org/{html.escape(item.get("doi", ""), quote=True)}" '
            f'target="_blank" rel="noopener">{_esc(item.get("title") or item.get("doi"))}</a></li>'
            for item in extras
        )
        extras_html = (
            f'<details class="extra"><summary>报告中额外出现的 DOI（{len(extras)}）</summary>'
            f'<p class="caveat">这些 DOI 不在教师提交列表中，通常来自报告引用的公开文献。</p>'
            f"<ul>{items}</ul></details>"
        )

    return (
        f'<section class="kpis">{kpi_html}</section>'
        f'<section class="alerts">{"".join(alerts)}</section>'
        '<div class="review-collapse-bar">'
        '<button class="btn ghost small" type="button" data-collapse="left">收起左侧</button>'
        '<button class="btn ghost small" type="button" data-collapse="right">收起右侧</button>'
        '<button class="btn ghost small" type="button" data-collapse="all">显示全部</button>'
        "</div>"
        '<div class="review-grid">'
        '<section class="card pane left"><div class="pane-head">'
        f'<h2>教师提交内容</h2>{origin_badge}</div>'
        f'<div class="pane-body"><div class="meta-line">{_esc(submission_meta)}</div>'
        '<p class="submission-hint">以下文字直接来自教师提交包；'
        "已自动去除提交模板、使用说明与论文清单。</p>"
        f"{profile_html}{message_html}{requirements_html}"
        f"{publications_html}{supplements_html}{files_html}{snapshot_notes}"
        '<p class="caveat">覆盖比例按 DOI、标题与关键词自动估计，仅用于人工复核提示。</p>'
        "</div></section>"
        '<section class="card pane right"><div class="pane-head"><h2>生成报告</h2>'
        f'<a class="btn ghost small" href="{html.escape(str(report.get("view_url") or "#"), quote=True)}">'
        '在新页面打开</a></div>'
        f'<div class="pane-body" style="padding:0">{report_html}</div>{extras_html}</section>'
        "</div>"
    )


def _review_comments_html(
    teacher: str,
    comments: list[dict[str, Any]] | None,
    *,
    author_default: str = "审核员",
) -> str:
    comments = comments or []
    items = "".join(
        '<div class="comment">'
        f'<div class="comment-meta"><b>{_esc(item.get("author"))}</b>'
        f' · {_esc(_short_time(item.get("created_at")))}</div>'
        f'<div class="comment-body">{_nl2br(item.get("body"))}</div>'
        "</div>"
        for item in comments
    )
    if not items:
        items = '<div class="empty">还没有审核意见。</div>'
    return (
        '<section class="card comments" id="comments">'
        f"<h2>审核意见（{len(comments)}）</h2>"
        f'<div class="comment-list">{items}</div>'
        '<form id="comment-form" class="comment-form" autocomplete="off">'
        '<div class="row"><div class="field">'
        '<label for="comment-author">姓名</label>'
        f'<input id="comment-author" type="text" maxlength="80" '
        f'value="{html.escape(author_default, quote=True)}" '
        'placeholder="审核人姓名"></div></div>'
        '<div class="field"><label for="comment-body">审核意见</label>'
        '<textarea id="comment-body" maxlength="5000" required '
        'placeholder="请填写需要补充、修正或确认的内容…"></textarea></div>'
        '<div class="form-actions">'
        '<button class="btn" type="submit" id="comment-submit">提交审核意见</button>'
        '<span class="comment-status" id="comment-status"></span></div>'
        "</form></section>"
    )


_CHANGE_STATUS = {
    "pending": ("待审核", "warm"),
    "applied": ("已应用", "ok"),
    "rejected": ("已拒绝", "miss"),
}
_CHANGE_MODE = {
    "append": "追加到报告末尾",
    "replace": "替换报告原文",
}


def _review_changes_html(
    teacher: str,
    changes: list[dict[str, Any]] | None,
    *,
    is_admin: bool = False,
    is_reviewer: bool = False,
    author_default: str = "",
    report_text: str = "",
) -> str:
    changes = changes or []
    pending = sum(1 for item in changes if item.get("status") == "pending")
    items: list[str] = []
    for item in changes:
        status = str(item.get("status") or "pending")
        status_label, status_class = _CHANGE_STATUS.get(status, (status, "info"))
        mode_label = _CHANGE_MODE.get(str(item.get("mode") or ""), str(item.get("mode") or ""))
        blocks = []
        old_text = str(item.get("old_text") or "")
        if item.get("mode") == "replace" and old_text:
            blocks.append(
                '<div class="change-block old"><b>原文</b>'
                f'<div class="change-text">{_nl2br(old_text)}</div></div>'
            )
        blocks.append(
            '<div class="change-block new"><b>修改为</b>'
            f'<div class="change-text">{_nl2br(item.get("new_text"))}</div></div>'
        )
        reason = str(item.get("reason") or "").strip()
        if reason:
            blocks.append(
                f'<div class="change-reason">说明：{_nl2br(reason)}</div>'
            )
        review_bits = []
        if item.get("reviewed_by"):
            review_bits.append(f'审核人：{_esc(item.get("reviewed_by"))}')
        if item.get("reviewed_at"):
            review_bits.append(_short_time(item.get("reviewed_at")))
        if item.get("review_note"):
            review_bits.append(f'备注：{_esc(item.get("review_note"))}')
        review_html = (
            f'<div class="change-review">{" · ".join(review_bits)}</div>'
            if review_bits
            else ""
        )
        actions = ""
        if is_admin and status == "pending":
            actions = (
                '<div class="change-actions">'
                f'<button class="btn small change-apply" type="button" '
                f'data-change-id="{int(item.get("id") or 0)}">通过并应用</button>'
                f'<button class="btn ghost small change-reject" type="button" '
                f'data-change-id="{int(item.get("id") or 0)}">拒绝</button>'
                "</div>"
            )
        items.append(
            f'<div class="change" data-change-id="{int(item.get("id") or 0)}" '
            f'data-status="{_esc(status)}">'
            '<div class="change-head">'
            f'<span class="badge {status_class}">{_esc(status_label)}</span>'
            f'<span class="change-meta">{_esc(mode_label)} · '
            f'提交人 {_esc(item.get("author"))} · '
            f'{_esc(_short_time(item.get("created_at")))}</span></div>'
            f'<div class="change-body">{"".join(blocks)}{review_html}</div>'
            f"{actions}</div>"
        )
    if not items:
        items.append(
            '<div class="empty">还没有修改建议。审核员可在下方提交，'
            "管理员审核通过后才会写入报告。</div>"
        )
    raw_report_html = ""
    if report_text:
        raw_report_html = (
            '<details class="raw-report"><summary>查看报告 Markdown 原文'
            "（替换模式可从这里精确复制原文）</summary>"
            f'<textarea class="raw-report-text" readonly>'
            f"{html.escape(report_text)}</textarea></details>"
        )
    form = (
        '<form id="change-form" class="comment-form" autocomplete="off">'
        '<div class="row">'
        '<div class="field"><label for="change-author">姓名</label>'
        f'<input id="change-author" type="text" maxlength="80" '
        f'value="{html.escape(author_default, quote=True)}" '
        'placeholder="审核人姓名"></div>'
        '<div class="field"><label for="change-mode">修改方式</label>'
        '<select id="change-mode"><option value="append">追加到报告末尾</option>'
        '<option value="replace">替换报告原文</option></select></div></div>'
        '<div class="field" id="change-old-field" hidden>'
        '<label for="change-old-text">报告中的原文（需完全一致）</label>'
        '<textarea id="change-old-text" maxlength="20000" '
        'placeholder="从上方报告中原样复制需要替换的片段…"></textarea>'
        '<span class="change-hint">原文必须在报告中恰好出现一次；'
        "报告更新后请重新提交。</span></div>"
        '<div class="field"><label for="change-new-text">修改内容</label>'
        '<textarea id="change-new-text" maxlength="20000" required '
        'placeholder="填写审核通过后要写入报告的内容…"></textarea></div>'
        '<div class="field"><label for="change-reason">修改说明（可选）</label>'
        '<input id="change-reason" type="text" maxlength="2000" '
        'placeholder="说明为什么需要这样修改"></div>'
        '<div class="form-actions">'
        '<button class="btn" type="submit" id="change-submit">提交修改建议</button>'
        '<span class="comment-status" id="change-status"></span></div>'
        "</form>"
    )
    return (
        '<section class="card comments" id="changes">'
        f"<h2>修改建议（{len(changes)}）"
        + (
            f'<span class="badge warm" style="margin-left:8px">待审核 {pending}</span>'
            if pending
            else ""
        )
        + "</h2>"
        '<p class="caveat">审核员可以提交报告修改建议；只有管理员点击'
        "“通过并应用”后才会写入报告，拒绝的修改不会生效。</p>"
        f'<div class="change-list">{"".join(items)}</div>'
        f"{raw_report_html}{form}</section>"
    )


_JOB_STATUS_LABELS = {
    "queued": ("排队中", "warm"),
    "running": ("生成中", "info"),
    "success": ("已完成", "ok"),
    "failed": ("失败", "miss"),
}
_JOB_KIND_LABELS = {"analyze": "上传分析", "regenerate": "重新生成"}


def _review_files_html(
    teacher: str, files_data: dict[str, Any] | None
) -> str:
    """审核员/管理员可见的文件与上传记录区块。"""
    if not files_data:
        return ""
    teacher_url = quote(teacher)

    def link(entry: dict[str, Any], scope: str, job_id: str = "") -> str:
        query = urlencode(
            {"scope": scope, "path": entry.get("path") or "", "job": job_id}
        )
        return f"/api/reviews/{teacher_url}/files/download?{query}"

    jobs = files_data.get("jobs") or []
    job_rows: list[str] = []
    for job in jobs:
        status = str(job.get("status") or "")
        status_label, status_class = _JOB_STATUS_LABELS.get(
            status, (status, "info")
        )
        kind = _JOB_KIND_LABELS.get(
            str(job.get("kind") or ""), str(job.get("kind") or "")
        )
        note_parts: list[str] = []
        if job.get("error"):
            note_parts.append(str(job.get("error")))
        if job.get("counts"):
            counts = job.get("counts") or {}
            note_parts.append(
                f"main {counts.get('main', 0)} / ref1 {counts.get('ref1', 0)}"
                f" / cited {counts.get('cited', 0)}"
            )
        if job.get("batch_id"):
            note_parts.append(f"批次 {job.get('batch_id')}")
        job_rows.append(
            "<tr>"
            f'<td class="muted">{_esc(_short_time(job.get("created_at")))}</td>'
            f"<td>{_esc(kind)}</td>"
            f'<td class="file-path">{_esc(job.get("filename") or "—")}</td>'
            f'<td><span class="badge {status_class}">{_esc(status_label)}</span></td>'
            f'<td class="muted">{_esc(_short_time(job.get("finished_at")))}</td>'
            f'<td class="muted">{_esc("；".join(note_parts) or "—")}</td>'
            "</tr>"
        )
    jobs_html = (
        '<div class="table-wrap files-table"><table><thead><tr>'
        "<th>提交时间</th><th>类型</th><th>文件</th><th>状态</th>"
        "<th>完成时间</th><th>说明</th></tr></thead><tbody>"
        + "".join(job_rows)
        + "</tbody></table></div>"
        if job_rows
        else '<div class="empty">暂无该教师的任务记录。</div>'
    )

    data_files = files_data.get("data_files") or []
    data_rows = "".join(
        "<tr>"
        f'<td class="file-path">{_esc(entry.get("path"))}</td>'
        f'<td>{_esc(entry.get("size_label"))}</td>'
        f'<td class="muted">{_esc(_short_time(entry.get("modified_at")))}</td>'
        f'<td><a class="btn ghost small" href="'
        f'{html.escape(link(entry, "data"), quote=True)}">查看 / 下载</a></td>'
        "</tr>"
        for entry in data_files
    )
    data_html = (
        '<div class="table-wrap files-table"><table><thead><tr>'
        "<th>文件路径</th><th>大小</th><th>修改时间</th><th>操作</th>"
        "</tr></thead><tbody>" + data_rows + "</tbody></table></div>"
        if data_rows
        else '<div class="empty">暂无入库文件。</div>'
    )

    uploads = files_data.get("uploads") or []
    upload_blocks: list[str] = []
    for group in uploads:
        files = group.get("files") or []
        rows = "".join(
            "<tr>"
            f'<td class="file-path">{_esc(entry.get("path"))}</td>'
            f'<td>{_esc(entry.get("size_label"))}</td>'
            f'<td class="muted">{_esc(_short_time(entry.get("modified_at")))}</td>'
            f'<td><a class="btn ghost small" href="'
            f'{html.escape(link(entry, "upload", str(group.get("job_id") or "")), quote=True)}">'
            "查看 / 下载</a></td></tr>"
            for entry in files
        )
        upload_blocks.append(
            '<details class="upload-group"><summary>'
            f'任务 {_esc(group.get("job_id"))} · '
            f'{_esc(group.get("filename") or "—")} · '
            f'{len(files)} 个文件</summary>'
            '<div class="table-wrap files-table"><table><thead><tr>'
            "<th>文件路径</th><th>大小</th><th>修改时间</th><th>操作</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table></div></details>"
        )
    uploads_html = (
        "".join(upload_blocks)
        if upload_blocks
        else (
            '<div class="notice-inline">原始上传文件未保留。'
            "设置 <code>CHECK_MENTOR_KEEP_UPLOADS=1</code> 后，新上传的原始文件"
            "会保留并在这里显示；入库后的 Markdown、元数据与快照仍可在上方查看。"
            "</div>"
        )
    )
    return (
        '<section class="card files" id="files">'
        '<h2>上传文件与记录<span class="badge info">审核可见</span></h2>'
        '<p class="caveat">仅审核员与管理员可见。展示该教师的入库文件、'
        "任务记录，以及服务保留的原始上传文件。</p>"
        f"<h3>任务记录（{len(jobs)}）</h3>{jobs_html}"
        f"<h3>入库文件（{len(data_files)}）</h3>{data_html}"
        f"<h3>原始上传文件（{len(uploads)} 个任务）</h3>{uploads_html}"
        "</section>"
    )


def _review_page(
    data: dict[str, Any],
    *,
    auth_mode: str = "off",
    csrf_token: str = "",
    nonce: str = "",
    is_reviewer: bool = False,
    is_admin: bool = False,
    can_edit: bool = False,
    username: str = "",
    comments: list[dict[str, Any]] | None = None,
    changes: list[dict[str, Any]] | None = None,
    files_data: dict[str, Any] | None = None,
    author_default: str = "审核员",
) -> str:
    teacher = str(data.get("teacher") or "")
    teacher_url = quote(teacher)
    title = f"{teacher} · 提交与报告对比"
    if is_reviewer:
        review_hint = (
            "当前为阅读模式：只能查看现有结果并提交审核意见。"
            "如需修改报告，请联系审核编辑。"
        )
    else:
        review_hint = (
            "当前为阅读模式：逐条核对教师提交的要求、论文与说明是否进入报告。"
            + (
                "你可以点击“编辑报告”直接修改，所有保存都会记录版本与署名。"
                if can_edit
                else "可以提交审核意见。"
            )
        )
    edit_links = ""
    if can_edit:
        edit_links = (
            f'<a href="/report/{teacher_url}/edit">编辑报告</a>'
            f'<a href="/report/{teacher_url}/versions">版本历史</a>'
            f'<a href="/api/teachers/{teacher_url}/skill">下载 Skill</a>'
        )
    head, tail = _REVIEW_HTML.split("__CONTENT__", 1)
    replacements = [
        ("__CSS__", _REVIEW_CSS),
        ("__AUTH_MODE__", auth_mode),
        ("__IS_REVIEWER__", "1" if is_reviewer else "0"),
        ("__REVIEW_HINT__", html.escape(review_hint)),
        ("__CSRF__", html.escape(csrf_token, quote=True)),
        ("__NONCE__", html.escape(nonce, quote=True)),
        ("__HOMEPAGE_URL__", f"/home/{teacher_url}"),
        ("__DASHBOARD_URL__", f"/dashboard/{teacher_url}"),
        ("__REPORT_URL__", f"/report/{teacher_url}"),
        ("__DOWNLOAD_URL__", f"/report/{teacher_url}/download"),
        ("__EDIT_LINKS__", edit_links),
        ("__PAGE_TITLE__", html.escape(title)),
        ("__TEACHER_ATTR__", html.escape(teacher, quote=True)),
        ("__TEACHER_TEXT__", html.escape(teacher)),
    ]
    for placeholder, value in replacements:
        head = head.replace(placeholder, value)
        tail = tail.replace(placeholder, value)
    return (
        head
        + _review_content(data)
        + _review_files_html(teacher, files_data)
        + _review_comments_html(teacher, comments, author_default=author_default)
        + tail
    )


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(workspace_root: str | Path | None = None) -> FastAPI:
    root = Path(
        workspace_root
        or os.getenv("CHECK_MENTOR_WORKSPACE", "").strip()
        or REPO_ROOT
    ).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    runtime = root / "runtime"
    uploads = runtime / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    auth_mode = os.getenv("CHECK_MENTOR_AUTH_MODE", "session").strip().lower()
    if auth_mode not in ("session", "token", "off"):
        logger.warning("未知 CHECK_MENTOR_AUTH_MODE=%r，回退为 session", auth_mode)
        auth_mode = "session"
    auth_store = AuthStore(runtime / "auth" / "auth.db", policy=AuthPolicy.from_env())
    reviewer_password = os.getenv("CHECK_MENTOR_REVIEWER_PASSWORD", "")
    reviewer_username = (
        os.getenv("CHECK_MENTOR_REVIEWER_USERNAME", "reviewer").strip() or "reviewer"
    )
    workers = _env_int("CHECK_MENTOR_JOB_WORKERS", 1)
    settings = Settings(
        workspace=root,
        uploads=uploads,
        jobs=JobStore(runtime / "jobs"),
        executor=ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="cm-job",
        ),
        max_upload_bytes=_env_int("CHECK_MENTOR_MAX_UPLOAD_MB", 200) * 1024 * 1024,
        max_batch_bytes=_env_int("CHECK_MENTOR_MAX_BATCH_MB", 500) * 1024 * 1024,
        max_batch_files=_env_int("CHECK_MENTOR_MAX_BATCH_FILES", 20),
        workers=workers,
        keep_uploads=_env_bool("CHECK_MENTOR_KEEP_UPLOADS", False),
        auth=auth_store,
        auth_mode=auth_mode,
        allow_api_token=_env_bool("CHECK_MENTOR_ALLOW_API_TOKEN", False),
        reviews=ReviewCommentStore(runtime / "reviews" / "comments.db"),
        changes=ReviewChangeStore(runtime / "reviews" / "changes.db"),
        versions=ReportVersionStore(runtime / "reports" / "versions.db"),
        teacher_status=TeacherStatusStore(
            runtime / "reviews" / "teacher_status.db"
        ),
        ai_usage=AIUsageStore(runtime / "ai" / "usage.db"),
        ai_edit_monthly_quota=_env_int("CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA", 100),
        reviewer_enabled=bool(reviewer_password) and auth_mode == "session",
        reviewer_username=reviewer_username,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info(
            "Check-Mentor web service started; workspace=%s auth_mode=%s",
            root,
            settings.auth_mode,
        )
        settings.auth.purge()
        if settings.auth_mode == "session":
            boot = settings.auth.ensure_bootstrap()
            if boot:
                logger.info("引导管理员已创建: %s", boot)
            if settings.auth.count_users() == 0:
                logger.warning(
                    "尚无登录账号，所有受保护路由都会被拒绝。请执行: "
                    "python -m core.auth --workspace %s add-user <用户名> --admin",
                    root,
                )
            if settings.reviewer_enabled:
                try:
                    settings.auth.ensure_reviewer_account(
                        settings.reviewer_username,
                        os.getenv("CHECK_MENTOR_REVIEWER_PASSWORD", ""),
                    )
                    logger.info(
                        "共享审核账号已就绪: %s（仅可查看报告/对比并提交意见）",
                        settings.reviewer_username,
                    )
                except ValueError as exc:
                    logger.error("共享审核账号初始化失败: %s", exc)
                    settings.reviewer_enabled = False
        elif settings.auth_mode == "token":
            if not os.getenv("CHECK_MENTOR_API_TOKEN", "").strip():
                logger.error(
                    "CHECK_MENTOR_AUTH_MODE=token 但 CHECK_MENTOR_API_TOKEN 为空；"
                    "受保护路由将返回 503（失败关闭）"
                )
        else:
            logger.warning(
                "认证已关闭（CHECK_MENTOR_AUTH_MODE=off）；禁止用于公网服务器"
            )
        # 上次进程退出时未完成的任务不会再被执行，标记为失败避免永远 pending
        for job in settings.jobs.list(1000):
            if job.get("status") in ("queued", "running"):
                settings.jobs.update(
                    job["id"],
                    status="failed",
                    finished_at=_now(),
                    error="服务重启导致任务中断，请重新提交",
                )
                if not settings.keep_uploads:
                    shutil.rmtree(settings.uploads / job["id"], ignore_errors=True)
        yield
        settings.executor.shutdown(wait=False, cancel_futures=True)

    docs_enabled = _env_bool("CHECK_MENTOR_ENABLE_DOCS", False)
    app = FastAPI(
        title="Check-Mentor 学术画像报告服务",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.settings = settings

    @app.middleware("http")
    async def access_control(request: Request, call_next):
        nonce = secrets.token_urlsafe(18)
        request.state.csp_nonce = nonce
        request.state.user = None
        request.state.session = None
        request.state.auth_via = None
        gate_response = _gate(settings, request)
        if gate_response is not None:
            return _apply_security_headers(gate_response, request, nonce)
        user = getattr(request.state, "user", None)
        if _is_reviewer(user) and not _reviewer_allowed(
            request.method, request.url.path
        ):
            return _apply_security_headers(
                _reviewer_forbidden(request), request, nonce
            )
        if _is_editor(user) and not _editor_allowed(
            request.method, request.url.path
        ):
            return _apply_security_headers(
                _editor_forbidden(request), request, nonce
            )
        response = await call_next(request)
        return _apply_security_headers(response, request, nonce)

    def _page(
        request: Request,
        *,
        page: str,
        title: str,
        eyebrow: str,
        lede: str,
        content: str,
    ) -> HTMLResponse:
        session = getattr(request.state, "session", None)
        user = getattr(request.state, "user", None)
        is_reviewer = _is_reviewer(user)
        is_editor = _is_editor(user)
        is_admin = _is_admin(request, settings)
        csrf = session.csrf_token if session else ""
        body = (
            _INDEX_HTML.replace("__CSS__", _INDEX_CSS)
            .replace("__PAGE_CONTENT__", content)
            .replace("__PAGE_TITLE__", html.escape(title))
            .replace("__PAGE_LEDE__", html.escape(lede))
            .replace("__PAGE__", html.escape(page, quote=True))
            .replace("__EYEBROW__", html.escape(eyebrow))
            .replace(
                "__NAV__",
                _site_nav(
                    is_reviewer=is_reviewer,
                    is_editor=is_editor,
                    is_admin=is_admin,
                    page=page,
                ),
            )
            .replace("__GITHUB_URL__", GITHUB_URL)
            .replace("__CSRF__", html.escape(csrf, quote=True))
            .replace("__AUTH_MODE__", settings.auth_mode)
            .replace("__IS_REVIEWER__", "1" if is_reviewer else "0")
            .replace("__IS_EDITOR__", "1" if is_editor else "0")
            .replace("__IS_ADMIN__", "1" if is_admin else "0")
            .replace("__ACCOUNT_BLOCK__", _account_block(request, settings))
            .replace("__NONCE__", html.escape(request.state.csp_nonce, quote=True))
        )
        return HTMLResponse(body)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        is_reviewer = _is_reviewer(getattr(request.state, "user", None))
        lede = (
            "浏览导师个人主页、官方报告与提交对比，并在对比页提交审核意见。"
            if is_reviewer
            else "浏览教师非官方主页、研究方向与公开学术信息。上传生成与审核功能已拆分为独立页面，可从顶部导航进入。"
        )
        return _page(
            request,
            page="gallery",
            title="导师主页与学术画像",
            eyebrow="CHECK-MENTOR · FACULTY HOMEPAGES",
            lede=lede,
            content=_GALLERY_HTML,
        )

    @app.get("/upload", response_class=HTMLResponse)
    def upload_page(request: Request) -> HTMLResponse:
        return _page(
            request,
            page="upload",
            title="上传与生成",
            eyebrow="CHECK-MENTOR · INGESTION",
            lede="上传教师论文 PDF、ZIP 提交包或 Markdown，系统会自动完成原文解析、分析、成文与报告生成。任务按提交顺序排队。",
            content=_UPLOAD_HTML,
        )

    @app.get("/review", response_class=HTMLResponse)
    def review_index(request: Request) -> HTMLResponse:
        return _page(
            request,
            page="review",
            title="审核工作台",
            eyebrow="CHECK-MENTOR · REVIEW",
            lede="查看教师通过状态与产物。点击“审核对比”进入单教师页面，可提交审核意见；报告修改请在“编辑报告”页完成。",
            content=_REVIEW_INDEX_HTML,
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/") -> HTMLResponse:
        if settings.auth_mode != "session":
            raise HTTPException(status_code=404, detail="未启用登录")
        target = _safe_next(next)
        session = settings.auth.get_session(request.cookies.get(SESSION_COOKIE))
        if session is not None:
            return RedirectResponse(target, status_code=303)
        csrf = request.cookies.get(LOGIN_CSRF_COOKIE) or secrets.token_urlsafe(32)
        setup_hint = ""
        if settings.auth.count_users() == 0:
            setup_hint = (
                "系统尚未创建账号。请在服务器上执行："
                "<br><code>python -m core.auth add-user &lt;用户名&gt; --admin</code>"
            )
        response = _render_login_page(
            csrf=csrf,
            next_url=target,
            setup_hint=setup_hint,
            reviewer_enabled=settings.reviewer_enabled,
        )
        _set_cookie(response, LOGIN_CSRF_COOKIE, csrf, request, max_age=600)
        return response

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request) -> Response:
        if settings.auth_mode != "session":
            raise HTTPException(status_code=404, detail="未启用登录")
        form = await request.form()
        next_url = _safe_next(str(form.get("next") or "/"))
        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        totp_code = str(form.get("totp") or "").strip()
        csrf_cookie = request.cookies.get(LOGIN_CSRF_COOKIE, "")
        csrf_form = str(form.get("csrf_token") or "")
        setup_hint = ""
        if settings.auth.count_users() == 0:
            setup_hint = (
                "系统尚未创建账号。请在服务器上执行："
                "<br><code>python -m core.auth add-user &lt;用户名&gt; --admin</code>"
            )
        if (
            not csrf_cookie
            or not csrf_form
            or not hmac.compare_digest(
                csrf_cookie.encode("utf-8"), csrf_form.encode("utf-8")
            )
            or not _origin_ok(request)
            or not _sec_fetch_ok(request)
        ):
            try:
                origin_netloc = urlsplit(
                    request.headers.get("origin", "")
                ).netloc
            except ValueError:
                origin_netloc = "<invalid>"
            logger.warning(
                "login CSRF rejected: cookie=%s form=%s match=%s origin_ok=%s "
                "sec_fetch=%r origin_host=%r host=%r scheme=%r xfp=%r "
                "referer=%r cookie_names=%r ua=%r",
                bool(csrf_cookie),
                bool(csrf_form),
                bool(csrf_cookie)
                and bool(csrf_form)
                and hmac.compare_digest(
                    csrf_cookie.encode("utf-8"), csrf_form.encode("utf-8")
                ),
                _origin_ok(request),
                request.headers.get("sec-fetch-site", ""),
                origin_netloc,
                request.headers.get("host", ""),
                request.url.scheme,
                request.headers.get("x-forwarded-proto", ""),
                request.headers.get("referer", ""),
                sorted(request.cookies.keys()),
                request.headers.get("user-agent", "")[:120],
            )
            issued = csrf_cookie or secrets.token_urlsafe(32)
            response = _render_login_page(
                csrf=issued,
                next_url=next_url,
                username=username,
                error="页面已过期，请重新提交。",
                setup_hint=setup_hint,
                status_code=403,
                reviewer_enabled=settings.reviewer_enabled,
            )
            _set_cookie(response, LOGIN_CSRF_COOKIE, issued, request, max_age=600)
            return response

        login_as = str(form.get("login_as") or "").strip()
        if login_as == "reviewer":
            if not settings.reviewer_enabled:
                raise HTTPException(status_code=404, detail="未启用审核登录")
            result = await run_in_threadpool(
                settings.auth.authenticate_reviewer,
                password,
                username=settings.reviewer_username,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
            if not result.ok:
                retry_after = (
                    result.retry_after if result.error == "rate_limited" else 0
                )
                message = (
                    "尝试次数过多，请稍后再试。"
                    if result.error == "rate_limited"
                    else "审核密码错误。"
                )
                response = _render_login_page(
                    csrf=csrf_cookie,
                    next_url=next_url,
                    setup_hint=setup_hint,
                    status_code=429 if retry_after else 401,
                    retry_after=retry_after,
                    reviewer_enabled=True,
                    reviewer_error=message,
                )
                _set_cookie(
                    response, LOGIN_CSRF_COOKIE, csrf_cookie, request, max_age=600
                )
                return response
        else:
            result = await run_in_threadpool(
                settings.auth.authenticate,
                username,
                password,
                totp_code,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
            if not result.ok:
                retry_after = (
                    result.retry_after if result.error == "rate_limited" else 0
                )
                message = (
                    "尝试次数过多，请稍后再试。"
                    if result.error == "rate_limited"
                    else "用户名、密码或验证码错误。"
                )
                response = _render_login_page(
                    csrf=csrf_cookie,
                    next_url=next_url,
                    username=username,
                    error=message,
                    setup_hint=setup_hint,
                    status_code=429 if retry_after else 401,
                    retry_after=retry_after,
                    reviewer_enabled=settings.reviewer_enabled,
                )
                _set_cookie(
                    response, LOGIN_CSRF_COOKIE, csrf_cookie, request, max_age=600
                )
                return response

        token = settings.auth.create_session(
            result.user,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
        )
        response = RedirectResponse(next_url, status_code=303)
        _set_cookie(
            response,
            SESSION_COOKIE,
            token,
            request,
            max_age=int(settings.auth.policy.session_hours * 3600),
        )
        _clear_cookie(response, LOGIN_CSRF_COOKIE, request)
        return response

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        if settings.auth_mode != "session":
            raise HTTPException(status_code=404, detail="未启用登录")
        form = await request.form()
        supplied = str(form.get("csrf_token") or "") or request.headers.get(
            "x-csrf-token", ""
        ).strip()
        session = getattr(request.state, "session", None)
        if session is None or not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), session.csrf_token.encode("utf-8")
        ):
            raise HTTPException(status_code=403, detail="CSRF 校验失败")
        settings.auth.revoke_session(request.cookies.get(SESSION_COOKIE))
        settings.auth.audit_event(
            "logout", session.user.username, _client_ip(request)
        )
        response = RedirectResponse("/login", status_code=303)
        _clear_cookie(response, SESSION_COOKIE, request)
        return response

    @app.get("/favicon.ico")
    def favicon() -> Response:
        path = _ASSETS_DIR / "favicon.ico"
        if not path.is_file():
            return Response(status_code=204)
        return FileResponse(
            path,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/favicon.svg")
    def favicon_svg() -> Response:
        path = _ASSETS_DIR / "favicon.svg"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="favicon not found")
        return FileResponse(
            path,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/apple-touch-icon.png")
    def apple_touch_icon() -> Response:
        path = _ASSETS_DIR / "apple-touch-icon.png"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="icon not found")
        return FileResponse(
            path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/site.webmanifest")
    def site_manifest() -> Response:
        path = _ASSETS_DIR / "site.webmanifest"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="manifest not found")
        return FileResponse(
            path,
            media_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/assets/{filename}")
    def branding_asset(filename: str) -> Response:
        if filename not in _PUBLIC_ASSETS:
            raise HTTPException(status_code=404, detail="asset not found")
        path = _ASSETS_DIR / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail="asset not found")
        return FileResponse(
            path,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "check-mentor", "version": "1.0.0"}

    @app.get("/api/teachers")
    def teachers(request: Request) -> dict[str, Any]:
        cfg = _settings(request)
        data = list_teachers(cfg.workspace)
        statuses = cfg.teacher_status.statuses()
        for item in data:
            status = statuses.get(item["name"]) or {}
            item["approved"] = bool(status.get("approved", False))
            item["status_updated_by"] = status.get("updated_by", "")
            item["status_updated_at"] = status.get("updated_at", "")
        return {"teachers": data, "count": len(data)}

    @app.post("/api/teachers/{teacher}/status")
    async def set_teacher_status(request: Request, teacher: str) -> JSONResponse:
        """管理员设置教师画像是否通过。"""
        _require_admin(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        raw = payload.get("approved")
        if isinstance(raw, bool):
            approved = raw
        else:
            value = str(raw if raw is not None else "").strip().lower()
            if value in ("1", "true", "yes", "on"):
                approved = True
            elif value in ("0", "false", "no", "off"):
                approved = False
            else:
                raise HTTPException(
                    status_code=400, detail="approved 必须是布尔值"
                )
        user = getattr(request.state, "user", None)
        updated_by = user.username if user else "admin"
        record = cfg.teacher_status.set_status(
            teacher, approved, updated_by=updated_by
        )
        if user is not None:
            settings.auth.audit_event(
                "teacher_status_changed",
                user.username,
                _client_ip(request),
                teacher=teacher,
                approved=approved,
            )
        return JSONResponse(record)

    @app.delete("/api/teachers/{teacher}")
    async def delete_teacher(request: Request, teacher: str) -> JSONResponse:
        """管理员删除教师画像及其数据、个人主页、报告、Dashboard、审核记录与任务记录。"""
        _require_admin(request, "仅管理员可以删除教师画像")
        cfg = _settings(request)
        teacher = _teacher_or_404(teacher)
        known = {item["name"] for item in list_teachers(cfg.workspace)}
        if teacher not in known and not (cfg.workspace / "data" / teacher).is_dir():
            raise HTTPException(status_code=404, detail="未找到该教师画像")

        payload = await _json_or_form(request)
        confirm = str(payload.get("confirm") or "").strip()
        if confirm != teacher:
            raise HTTPException(
                status_code=400, detail="请输入教师姓名确认删除"
            )

        jobs = cfg.jobs.list(None)
        active = [
            job
            for job in jobs
            if job.get("teacher") == teacher
            and job.get("status") in ("queued", "running")
        ]
        if active:
            raise HTTPException(
                status_code=409,
                detail="该教师有排队或运行中的任务，请等待完成后再删除",
            )

        result = delete_teacher_profile(
            cfg.workspace,
            teacher,
            cache_dir=REPO_ROOT / "cache",
            extra_log_dirs=[Path.cwd() / "log"],
        )
        review_cleanup: dict[str, int] = {}
        try:
            review_cleanup["status"] = (
                1 if cfg.teacher_status.delete(teacher) else 0
            )
            review_cleanup["comments"] = cfg.reviews.delete_for_teacher(teacher)
            review_cleanup["changes"] = cfg.changes.delete_for_teacher(teacher)
            review_cleanup["versions"] = cfg.versions.delete_for_teacher(teacher)
            backups = cfg.workspace / "runtime" / "reviews" / "backups"
            review_cleanup["backups"] = 0
            if backups.is_dir():
                for path in sorted(backups.glob(f"{teacher}-*.md")):
                    if path.is_file() or path.is_symlink():
                        try:
                            path.unlink()
                            review_cleanup["backups"] += 1
                        except Exception as exc:
                            result["errors"].append(f"{path}: {exc}")
        except Exception as exc:
            result["errors"].append(f"审核数据清理失败: {exc}")

        deleted_jobs: list[str] = []
        for job in jobs:
            if job.get("teacher") != teacher:
                continue
            if job.get("status") in ("queued", "running"):
                continue
            job_id = str(job.get("id") or "")
            if not job_id:
                continue
            shutil.rmtree(cfg.uploads / job_id, ignore_errors=True)
            if cfg.jobs.delete(job_id):
                deleted_jobs.append(job_id)

        user = getattr(request.state, "user", None)
        if user is not None:
            cfg.auth.audit_event(
                "teacher_deleted",
                user.username,
                _client_ip(request),
                teacher=teacher,
                removed=len(result["removed"]),
                deleted_jobs=len(deleted_jobs),
            )

        result["review_cleanup"] = review_cleanup
        result["deleted_jobs"] = deleted_jobs
        result["ok"] = not result["errors"]
        return JSONResponse(result)

    @app.post("/api/analyze")
    async def analyze(
        request: Request,
        files: list[UploadFile] = File(...),
        teacher: Optional[str] = Form(None),
        test_mode: bool = Form(False),
        language: str = Form("Chinese"),
        use_mineru: str = Form("auto"),
    ) -> JSONResponse:
        cfg = _settings(request)
        if not os.getenv("OPENAI_API_KEY", "").strip():
            raise HTTPException(
                status_code=503,
                detail="服务端未配置 OPENAI_API_KEY，无法生成报告",
            )
        if not files:
            raise HTTPException(status_code=400, detail="请至少上传一个文件")
        if use_mineru not in ("auto", "always", "never"):
            raise HTTPException(status_code=400, detail="use_mineru 取值不合法")
        language = (language or "Chinese").strip()[:40] or "Chinese"
        teacher_name = safe_teacher(teacher) if teacher else None

        job_id = uuid.uuid4().hex[:12]
        job_dir = cfg.uploads / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        total = {"total": 0}
        try:
            for index, upload in enumerate(files):
                dest = await _save_upload_file(
                    upload,
                    job_dir,
                    index,
                    total=total,
                    limit=cfg.max_upload_bytes,
                    detail=(
                        "上传总大小超过限制"
                        f"（{cfg.max_upload_bytes // 1048576} MB）"
                    ),
                )
                if dest is not None:
                    saved.append(dest)
        except HTTPException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            logger.exception("Upload failed")
            raise HTTPException(status_code=400, detail=f"文件上传失败: {exc}") from exc

        if not saved:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail="上传内容为空")
        if len(saved) > 1 and not teacher_name:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise HTTPException(
                status_code=400,
                detail="上传多个文件时请填写教师姓名，或改为上传一个 ZIP 提交包",
            )

        input_path = saved[0] if len(saved) == 1 else job_dir
        filename = saved[0].name if len(saved) == 1 else f"{len(saved)} files"
        job = {
            "id": job_id,
            "kind": "analyze",
            "status": "queued",
            "teacher": teacher_name,
            "filename": filename,
            "created_at": _now(),
            "updated_at": _now(),
        }
        cfg.jobs.save(job)
        cfg.executor.submit(
            _run_job,
            cfg,
            job_id,
            input_path,
            teacher_name,
            bool(test_mode),
            language,
            use_mineru,
            job_dir,
        )
        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        return JSONResponse(
            _public_job(job, queue_positions=positions, queue_total=queue_total),
            status_code=202,
        )

    @app.post("/api/analyze/batch")
    async def analyze_batch(
        request: Request,
        files: list[UploadFile] = File(...),
        teacher: Optional[str] = Form(None),
        test_mode: bool = Form(False),
        language: str = Form("Chinese"),
        use_mineru: str = Form("auto"),
    ) -> JSONResponse:
        """批量上传：每个文件作为一份独立提交，分别进入处理队列。

        与 ``/api/analyze`` 不同，多个文件不会合并成一个任务。教师姓名由
        每份提交包自行推导；仅上传单个文件时才允许显式指定 ``teacher``。
        """
        cfg = _settings(request)
        if not os.getenv("OPENAI_API_KEY", "").strip():
            raise HTTPException(
                status_code=503,
                detail="服务端未配置 OPENAI_API_KEY，无法生成报告",
            )
        if not files:
            raise HTTPException(status_code=400, detail="请至少上传一个文件")
        if len(files) > cfg.max_batch_files:
            raise HTTPException(
                status_code=400,
                detail=f"单次批量上传最多 {cfg.max_batch_files} 个文件",
            )
        if use_mineru not in ("auto", "always", "never"):
            raise HTTPException(status_code=400, detail="use_mineru 取值不合法")
        language = (language or "Chinese").strip()[:40] or "Chinese"
        teacher_name = safe_teacher(teacher) if teacher else None
        if teacher_name and len(files) > 1:
            raise HTTPException(
                status_code=400,
                detail="批量上传时每个文件独立提交，不能统一指定教师姓名；"
                "请把教师姓名写在各自提交包中",
            )

        batch_id = uuid.uuid4().hex[:12]
        total = {"total": 0}
        entries: list[dict[str, Any]] = []
        job_dirs: list[Path] = []
        try:
            for index, upload in enumerate(files):
                job_id = uuid.uuid4().hex[:12]
                job_dir = cfg.uploads / job_id
                job_dir.mkdir(parents=True, exist_ok=True)
                job_dirs.append(job_dir)
                dest = await _save_upload_file(
                    upload,
                    job_dir,
                    index,
                    total=total,
                    limit=cfg.max_batch_bytes,
                    detail=(
                        "批量上传总大小超过限制"
                        f"（{cfg.max_batch_bytes // 1048576} MB）"
                    ),
                    file_limit=cfg.max_upload_bytes,
                    file_detail=(
                        f"第 {index + 1} 个文件超过单文件大小限制"
                        f"（{cfg.max_upload_bytes // 1048576} MB）"
                    ),
                )
                if dest is None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"第 {index + 1} 个文件内容为空",
                    )
                entries.append(
                    {
                        "job_id": job_id,
                        "job_dir": job_dir,
                        "input_path": dest,
                        "filename": dest.name,
                    }
                )
        except HTTPException:
            for job_dir in job_dirs:
                shutil.rmtree(job_dir, ignore_errors=True)
            raise
        except Exception as exc:
            for job_dir in job_dirs:
                shutil.rmtree(job_dir, ignore_errors=True)
            logger.exception("Batch upload failed")
            raise HTTPException(
                status_code=400, detail=f"批量文件上传失败: {exc}"
            ) from exc

        jobs: list[dict[str, Any]] = []
        submitted = 0
        try:
            for entry in entries:
                job = {
                    "id": entry["job_id"],
                    "kind": "analyze",
                    "status": "queued",
                    "teacher": teacher_name,
                    "filename": entry["filename"],
                    "batch_id": batch_id,
                    "created_at": _now(),
                    "updated_at": _now(),
                }
                cfg.jobs.save(job)
                jobs.append(job)
                cfg.executor.submit(
                    _run_job,
                    cfg,
                    entry["job_id"],
                    entry["input_path"],
                    teacher_name,
                    bool(test_mode),
                    language,
                    use_mineru,
                    entry["job_dir"],
                )
                submitted += 1
        except Exception as exc:
            logger.exception("Batch job submission failed")
            # 已提交的任务继续运行并自行清理；只回滚尚未提交的部分
            for entry in entries[submitted:]:
                cfg.jobs.update(
                    entry["job_id"],
                    status="failed",
                    finished_at=_now(),
                    error=f"任务提交失败: {exc}"[:2000],
                )
                shutil.rmtree(entry["job_dir"], ignore_errors=True)
            raise HTTPException(status_code=500, detail="任务提交失败") from exc

        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        public_jobs = [
            _public_job(job, queue_positions=positions, queue_total=queue_total)
            for job in jobs
        ]
        snapshot = _queue_snapshot(cfg)
        return JSONResponse(
            {
                "batch_id": batch_id,
                "count": len(public_jobs),
                "jobs": public_jobs,
                "queue": snapshot,
            },
            status_code=202,
        )

    @app.post("/api/teachers/{teacher}/generate")
    def generate(
        request: Request,
        teacher: str,
        test_mode: bool = Form(False),
        language: str = Form("Chinese"),
    ) -> JSONResponse:
        """使用已有的 data/<teacher> 重新生成报告，无需重新上传。"""
        cfg = _settings(request)
        teacher = safe_teacher(teacher)
        if not os.getenv("OPENAI_API_KEY", "").strip():
            raise HTTPException(
                status_code=503,
                detail="服务端未配置 OPENAI_API_KEY，无法生成报告",
            )
        data_root = cfg.workspace / "data" / teacher
        if not data_root.is_dir():
            raise HTTPException(status_code=404, detail="未找到该教师的已入库数据")
        for job in cfg.jobs.list(100):
            if (
                job.get("status") in ("queued", "running")
                and job.get("teacher") == teacher
            ):
                raise HTTPException(
                    status_code=409,
                    detail="该教师已有任务在排队或运行中，请等待完成后重试",
                )

        language = (language or "Chinese").strip()[:40] or "Chinese"
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": "regenerate",
            "status": "queued",
            "teacher": teacher,
            "filename": f"复用 data/{teacher}",
            "created_at": _now(),
            "updated_at": _now(),
        }
        cfg.jobs.save(job)
        cfg.executor.submit(
            _run_job,
            cfg,
            job_id,
            None,
            teacher,
            bool(test_mode),
            language,
            "auto",
            None,
            "regenerate",
        )
        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        return JSONResponse(
            _public_job(job, queue_positions=positions, queue_total=queue_total),
            status_code=202,
        )

    @app.post("/api/teachers/{teacher}/homepage")
    async def generate_homepage(request: Request, teacher: str) -> JSONResponse:
        """基于已入库材料生成非官方个人主页（独立于官方报告）。"""
        cfg = _settings(request)
        teacher = safe_teacher(teacher)
        payload: dict[str, Any] = {}
        try:
            payload = await _json_or_form(request)
        except Exception:
            payload = {}
        include_web = payload.get("include_web")
        if include_web is None:
            include_web = True
        language = str(payload.get("language") or "Chinese").strip()[:40] or "Chinese"
        try:
            job = _enqueue_homepage_job(
                cfg,
                teacher,
                include_web=bool(include_web),
                language=language,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        return JSONResponse(
            _public_job(job, queue_positions=positions, queue_total=queue_total),
            status_code=202,
        )

    @app.post("/api/homepages/rebuild")
    async def rebuild_homepages(request: Request) -> JSONResponse:
        """管理员批量重建已有教师的个人主页。"""
        cfg = _settings(request)
        _require_admin(request, detail="仅管理员可以批量重建主页")
        payload: dict[str, Any] = {}
        try:
            payload = await _json_or_form(request)
        except Exception:
            payload = {}
        include_web = payload.get("include_web")
        if include_web is None:
            include_web = True
        language = str(payload.get("language") or "Chinese").strip()[:40] or "Chinese"
        teachers = list_homepage_teachers(cfg.workspace)
        if not teachers:
            raise HTTPException(status_code=404, detail="没有可重建的教师数据")
        queued: list[str] = []
        skipped: list[dict[str, str]] = []
        for name in teachers:
            try:
                _enqueue_homepage_job(
                    cfg,
                    name,
                    include_web=bool(include_web),
                    language=language,
                )
                queued.append(name)
            except Exception as exc:
                skipped.append({"teacher": name, "reason": str(exc)})
        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        return JSONResponse(
            {
                "status": "queued",
                "count": len(queued),
                "teachers": queued,
                "skipped": skipped,
                "queue_total": queue_total,
            },
            status_code=202,
        )

    @app.get("/api/queue")
    def queue(request: Request) -> dict[str, Any]:
        """处理队列快照：运行中、按位置排序的排队任务与最近完成。"""
        return _queue_snapshot(_settings(request))

    @app.get("/api/jobs")
    def jobs(request: Request, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(100, limit))
        cfg = _settings(request)
        all_jobs = cfg.jobs.list(None)
        positions, queue_total = _queue_positions(all_jobs)
        data = [
            _public_job(job, queue_positions=positions, queue_total=queue_total)
            for job in all_jobs[:limit]
        ]
        return {"jobs": data, "count": len(data), "queue_total": queue_total}

    @app.get("/api/jobs/{job_id}")
    def job_detail(request: Request, job_id: str) -> dict[str, Any]:
        cfg = _settings(request)
        job = cfg.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        positions, queue_total = _queue_positions(cfg.jobs.list(None))
        return _public_job(
            job, queue_positions=positions, queue_total=queue_total
        )

    @app.get("/review/{teacher}", response_class=HTMLResponse)
    def review_page(request: Request, teacher: str) -> HTMLResponse:
        teacher = _teacher_or_404(teacher)
        root_ = _settings(request).workspace
        has_data = (root_ / "data" / teacher).is_dir()
        has_report = _artifact_path(
            root_, teacher, f"{teacher}{REPORT_SUFFIX}"
        ).is_file()
        if not (has_data or has_report):
            raise HTTPException(status_code=404, detail="未找到该教师的分析数据")
        try:
            data = build_review(teacher, root_)
        except Exception as exc:
            logger.exception("Review data build failed")
            raise HTTPException(status_code=500, detail=f"审核数据生成失败: {exc}") from exc
        session = getattr(request.state, "session", None)
        user = getattr(request.state, "user", None)
        is_reviewer = _is_reviewer(user)
        cfg = _settings(request)
        is_admin = _is_admin(request, settings)
        can_edit = _can_edit_reports(request, settings)
        can_view_files = is_reviewer or _is_editor(user) or is_admin
        comments = cfg.reviews.list(teacher)
        changes = cfg.changes.list_for_teacher(teacher)
        files_data = (
            _teacher_files_payload(cfg, teacher) if can_view_files else None
        )
        author_default = "" if is_reviewer else (user.username if user else "审核员")
        return HTMLResponse(
            _review_page(
                data,
                auth_mode=settings.auth_mode,
                csrf_token=session.csrf_token if session else "",
                nonce=request.state.csp_nonce,
                is_reviewer=is_reviewer,
                is_admin=is_admin,
                can_edit=can_edit,
                username=user.username if user else "",
                comments=comments,
                changes=changes,
                files_data=files_data,
                author_default=author_default,
            )
        )

    @app.post("/api/reviews/{teacher}/comments")
    async def add_review_comment(request: Request, teacher: str) -> JSONResponse:
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        author = str(payload.get("author") or "").strip()[:80] or "审核员"
        body = str(payload.get("comment") or "").strip()
        if not body:
            raise HTTPException(status_code=400, detail="审核意见不能为空")
        if len(body) > 5000:
            raise HTTPException(status_code=400, detail="审核意见过长（最多 5000 字）")
        user = getattr(request.state, "user", None)
        comment = cfg.reviews.add(
            teacher,
            author,
            body,
            username=user.username if user else "",
            user_id=user.id if user else 0,
            ip=_client_ip(request),
        )
        if user is not None:
            settings.auth.audit_event(
                "review_comment",
                user.username,
                _client_ip(request),
                teacher=teacher,
                author=author,
                chars=len(body),
            )
        return JSONResponse(comment, status_code=201)

    @app.post("/api/reviews/{teacher}/changes")
    async def add_review_change(request: Request, teacher: str) -> JSONResponse:
        """审核员提交修改建议；管理员审核通过后才会写入报告。"""
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        author = str(payload.get("author") or "").strip()[:80] or "审核员"
        user = getattr(request.state, "user", None)
        try:
            change = cfg.changes.add(
                teacher,
                author,
                mode=str(payload.get("mode") or "append"),
                new_text=str(payload.get("new_text") or ""),
                old_text=str(payload.get("old_text") or ""),
                reason=str(payload.get("reason") or ""),
                username=user.username if user else "",
                user_id=user.id if user else 0,
                ip=_client_ip(request),
            )
        except ReviewChangeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if user is not None:
            settings.auth.audit_event(
                "review_change_submitted",
                user.username,
                _client_ip(request),
                teacher=teacher,
                change_id=change["id"],
                mode=change["mode"],
            )
        return JSONResponse(change, status_code=201)

    @app.get("/api/reviews/{teacher}/files")
    def review_files(request: Request, teacher: str) -> dict[str, Any]:
        """审核员 / 管理员查看教师的入库文件、任务记录与保留的上传文件。"""
        _require_staff(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        return _teacher_files_payload(cfg, teacher)

    @app.get("/api/reviews/{teacher}/files/download")
    def review_file_download(
        request: Request,
        teacher: str,
        scope: str = "data",
        path: str = "",
        job: str = "",
    ) -> FileResponse:
        _require_staff(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        relative = _safe_relative_path(path)
        target = _resolve_teacher_file(
            cfg, teacher, scope=scope, relative=relative, job_id=job
        )
        return _teacher_file_response(target)

    @app.get("/api/reviews/changes")
    def list_review_changes(
        request: Request, status: str = "pending", limit: int = 200
    ) -> dict[str, Any]:
        """管理员查看全部修改建议（默认只看待审核）。"""
        _require_admin(request)
        cfg = _settings(request)
        try:
            changes = cfg.changes.list_changes(status, limit)
        except ReviewChangeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return {
            "changes": changes,
            "count": len(changes),
            "pending": cfg.changes.count_pending(),
        }

    @app.post("/api/reviews/changes/{change_id}/apply")
    async def apply_review_change(request: Request, change_id: int) -> JSONResponse:
        """管理员通过并应用修改：写入报告，并保留变更前的备份。"""
        _require_admin(request)
        cfg = _settings(request)
        payload = await _json_or_form(request)
        note = str(payload.get("note") or "").strip()[:2000]
        change = cfg.changes.get(change_id)
        if change is None:
            raise HTTPException(status_code=404, detail="修改建议不存在")
        teacher = _review_teacher_or_404(cfg, change["teacher"])
        report_path = _artifact_path(
            cfg.workspace, teacher, f"{teacher}{REPORT_SUFFIX}"
        )
        if not report_path.is_file():
            raise HTTPException(status_code=404, detail="报告尚未生成")
        user = getattr(request.state, "user", None)
        admin = user.username if user else "admin"
        try:
            updated = cfg.changes.apply(
                change_id,
                report_path=report_path,
                admin=admin,
                backup_dir=cfg.workspace / "runtime" / "reviews" / "backups",
                note=note,
            )
        except ReviewChangeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if user is not None:
            settings.auth.audit_event(
                "review_change_applied",
                user.username,
                _client_ip(request),
                teacher=teacher,
                change_id=change_id,
                mode=updated["mode"],
            )
        return JSONResponse(updated)

    @app.post("/api/reviews/changes/{change_id}/reject")
    async def reject_review_change(request: Request, change_id: int) -> JSONResponse:
        """管理员拒绝修改建议；报告文件保持不变。"""
        _require_admin(request)
        cfg = _settings(request)
        payload = await _json_or_form(request)
        note = str(payload.get("note") or "").strip()[:2000]
        user = getattr(request.state, "user", None)
        admin = user.username if user else "admin"
        try:
            updated = cfg.changes.reject(change_id, admin=admin, note=note)
        except ReviewChangeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if user is not None:
            settings.auth.audit_event(
                "review_change_rejected",
                user.username,
                _client_ip(request),
                teacher=updated["teacher"],
                change_id=change_id,
            )
        return JSONResponse(updated)

    @app.get("/home/{teacher}", response_class=HTMLResponse)
    def homepage(request: Request, teacher: str) -> FileResponse:
        """非官方个人主页：缺失时用规则回退按需生成，不调用模型。"""
        teacher = _teacher_or_404(teacher)
        root_ = _settings(request).workspace
        target = _artifact_path(root_, teacher, f"{teacher}{HOMEPAGE_SUFFIX}")
        if not target.is_file():
            has_data = (root_ / "data" / teacher).is_dir()
            if not has_data:
                raise HTTPException(status_code=404, detail="未找到该教师的入库数据")
            try:
                target = build_homepage(
                    teacher,
                    workspace_root=root_,
                    refresh=False,
                    include_web=False,
                    language="Chinese",
                    use_llm=False,
                )
            except Exception as exc:
                logger.exception("Homepage generation failed")
                raise HTTPException(
                    status_code=500, detail=f"主页生成失败: {exc}"
                ) from exc
        return FileResponse(
            target,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/dashboard/{teacher}", response_class=HTMLResponse)
    def dashboard(request: Request, teacher: str) -> FileResponse:
        teacher = _teacher_or_404(teacher)
        root_ = _settings(request).workspace
        target = _artifact_path(root_, teacher, f"{teacher}{DASHBOARD_SUFFIX}")
        if not target.is_file():
            has_data = (root_ / "data" / teacher).is_dir()
            has_report = _artifact_path(root_, teacher, f"{teacher}{REPORT_SUFFIX}").is_file()
            if not (has_data or has_report):
                raise HTTPException(status_code=404, detail="未找到该教师的分析数据")
            try:
                target = build_dashboard(teacher, workspace_root=root_)
            except Exception as exc:
                logger.exception("Dashboard generation failed")
                raise HTTPException(status_code=500, detail=f"Dashboard 生成失败: {exc}") from exc
        return FileResponse(
            target,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/report/{teacher}/download")
    def report_download(request: Request, teacher: str) -> FileResponse:
        teacher = _teacher_or_404(teacher)
        target = _artifact_path(
            _settings(request).workspace, teacher, f"{teacher}{REPORT_SUFFIX}"
        )
        if not target.is_file():
            raise HTTPException(status_code=404, detail="报告尚未生成")
        return FileResponse(
            target,
            media_type="text/markdown; charset=utf-8",
            filename=f"{teacher}{REPORT_SUFFIX}",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/report/{teacher}", response_class=HTMLResponse)
    def report(request: Request, teacher: str) -> HTMLResponse:
        teacher = _teacher_or_404(teacher)
        target = _artifact_path(
            _settings(request).workspace, teacher, f"{teacher}{REPORT_SUFFIX}"
        )
        if not target.is_file():
            raise HTTPException(status_code=404, detail="报告尚未生成")
        text = target.read_text(encoding="utf-8", errors="replace")
        return HTMLResponse(
            _report_page(teacher, text),
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------
    # 报告编辑、AI 协同修改、版本历史与 Skill 下载
    # ------------------------------------------------------------------

    @app.get("/report/{teacher}/edit", response_class=HTMLResponse)
    def report_edit_page(request: Request, teacher: str) -> HTMLResponse:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        content, latest = _ensure_versions_current(cfg, teacher)
        session = getattr(request.state, "session", None)
        return HTMLResponse(
            _editor_page(
                teacher,
                content,
                username=_current_author(request),
                version=int(latest.get("version") or 1),
                csrf=session.csrf_token if session else "",
                nonce=request.state.csp_nonce,
                auth_mode=cfg.auth_mode,
                sidebar_html=_editor_left_sidebar_html(teacher, cfg.workspace),
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/report/{teacher}/versions", response_class=HTMLResponse)
    def report_versions_page(request: Request, teacher: str) -> HTMLResponse:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        _, latest = _ensure_versions_current(cfg, teacher)
        versions = cfg.versions.list(teacher)
        return _page(
            request,
            page="versions",
            title=f"版本历史 · {teacher}",
            eyebrow="CHECK-MENTOR · VERSION HISTORY",
            lede="每次保存都会生成新版本；作者由登录账号强制署名，恢复旧版本也不会删除历史。",
            content=_versions_content_html(
                teacher, versions, int(latest.get("version") or 1)
            ),
        )

    @app.get("/admin/users", response_class=HTMLResponse)
    def admin_users_page(request: Request) -> HTMLResponse:
        _require_admin(request, "仅管理员可以管理账号")
        cfg = _settings(request)
        users = cfg.auth.list_users()
        return _page(
            request,
            page="users",
            title="用户管理",
            eyebrow="CHECK-MENTOR · ACCESS CONTROL",
            lede="创建多个审核编辑账号，控制登录、密码、启用状态与报告编辑权限。",
            content=_users_content_html(users),
        )

    @app.get("/admin/activity", response_class=HTMLResponse)
    def admin_activity_page(request: Request) -> HTMLResponse:
        _require_admin(request, "仅管理员可以查看使用审计")
        cfg = _settings(request)
        users = cfg.auth.list_users()
        month_started = month_start_epoch()
        ai_model = (
            os.getenv("LLM_MODEL_FRONT", "").strip()
            or os.getenv("LLM_MODEL", "").strip()
            or "未配置"
        )
        return _page(
            request,
            page="activity",
            title="使用审计",
            eyebrow="CHECK-MENTOR · AI USAGE & CHANGES",
            lede="统一查看各账号提交的报告修改、审核意见，以及本月 AI 协同修改额度与每次调用的模型、耗时和 Tokens。",
            content=_admin_activity_content_html(
                users,
                cfg.versions.list_all(150),
                cfg.versions.summary_by_author(),
                cfg.reviews.summary_by_actor(),
                cfg.ai_usage.summary_by_user(since=month_started),
                cfg.ai_usage.list_recent(150),
                monthly_quota=int(cfg.ai_edit_monthly_quota or 0),
                ai_model=ai_model,
            ),
        )

    @app.post("/api/reports/{teacher}/versions")
    async def save_report_version(request: Request, teacher: str) -> JSONResponse:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        content = str(payload.get("content") or "")
        message = str(payload.get("message") or "").strip()[:2000]
        if not content.strip():
            raise HTTPException(status_code=400, detail="报告内容不能为空")
        if len(content) > 500_000:
            raise HTTPException(status_code=400, detail="报告内容过长")
        if not content.lstrip().startswith("# "):
            raise HTTPException(status_code=400, detail="报告必须以一级标题开头")
        current, latest = _ensure_versions_current(cfg, teacher)
        base_version = payload.get("base_version")
        if base_version is not None:
            try:
                base = int(base_version)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="base_version 不合法")
            if base != int(latest.get("version") or 0):
                raise HTTPException(
                    status_code=409,
                    detail="报告已被其他用户更新，请刷新后重新编辑",
                )
        author = _current_author(request)
        kind = str(payload.get("kind") or "edit").strip().lower()
        if kind not in ("edit", "ai"):
            kind = "edit"
        version = cfg.versions.save(
            teacher,
            content,
            author=author,
            message=message or ("AI 协同修改" if kind == "ai" else "编辑报告"),
            kind=kind,
            parent_version=int(latest.get("version") or 0),
            ip=_client_ip(request),
        )
        _write_report_atomic(cfg.workspace, teacher, content)
        _refresh_homepage_after_report(cfg, teacher)
        cfg.auth.audit_event(
            "report_version_saved",
            author,
            _client_ip(request),
            teacher=teacher,
            version=version["version"],
            chars=len(content),
        )
        return JSONResponse(version, status_code=201)

    @app.get("/api/reports/{teacher}/versions")
    def list_report_versions(request: Request, teacher: str) -> dict[str, Any]:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        _, latest = _ensure_versions_current(cfg, teacher)
        return {
            "teacher": teacher,
            "latest_version": int(latest.get("version") or 1),
            "versions": cfg.versions.list(teacher),
        }

    @app.get("/api/reports/{teacher}/versions/diff")
    def diff_report_versions(
        request: Request, teacher: str, from_version: int = 0, to_version: int = 0
    ) -> dict[str, Any]:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        _, latest = _ensure_versions_current(cfg, teacher)
        left = int(from_version or latest.get("version") or 1)
        right = int(to_version or latest.get("version") or 1)
        try:
            return cfg.versions.diff(teacher, left, right)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/reports/{teacher}/versions/{version}")
    def get_report_version(
        request: Request, teacher: str, version: int
    ) -> dict[str, Any]:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        item = cfg.versions.get(teacher, int(version))
        if item is None:
            raise HTTPException(status_code=404, detail="版本不存在")
        item["html"] = _markdown_report_html(str(item.get("content") or ""))
        return item

    @app.post("/api/reports/{teacher}/versions/{version}/restore")
    async def restore_report_version(
        request: Request, teacher: str, version: int
    ) -> JSONResponse:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        item = cfg.versions.get(teacher, int(version))
        if item is None:
            raise HTTPException(status_code=404, detail="版本不存在")
        payload = await _json_or_form(request)
        author = _current_author(request)
        message = str(payload.get("message") or "").strip()[:2000]
        restored = cfg.versions.save(
            teacher,
            str(item.get("content") or ""),
            author=author,
            message=message or f"恢复自 v{int(version)}",
            kind="restore",
            parent_version=int(item.get("version") or 0),
            ip=_client_ip(request),
        )
        _write_report_atomic(cfg.workspace, teacher, str(item.get("content") or ""))
        _refresh_homepage_after_report(cfg, teacher)
        cfg.auth.audit_event(
            "report_version_restored",
            author,
            _client_ip(request),
            teacher=teacher,
            source_version=int(version),
            version=restored["version"],
        )
        return JSONResponse(restored, status_code=201)

    @app.post("/api/reports/{teacher}/preview")
    async def preview_report(request: Request, teacher: str) -> dict[str, Any]:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        content = str(payload.get("content") or "")
        if len(content) > 500_000:
            raise HTTPException(status_code=400, detail="报告内容过长")
        return {"teacher": teacher, "html": _markdown_preview_html(content)}

    def _llm_usage_counts(result: Any) -> tuple[int, int, int]:
        metadata = getattr(result, "response_metadata", {}) or {}
        usage: dict[str, Any] = {}
        if isinstance(metadata, dict):
            for key in ("token_usage", "usage", "usage_metadata"):
                value = metadata.get(key)
                if isinstance(value, dict):
                    usage = value
                    break
        if not usage:
            value = getattr(result, "usage_metadata", None)
            if isinstance(value, dict):
                usage = value
        prompt = int(
            usage.get("prompt_tokens")
            or usage.get("input_tokens")
            or usage.get("input_token_count")
            or 0
        )
        completion = int(
            usage.get("completion_tokens")
            or usage.get("output_tokens")
            or usage.get("output_token_count")
            or 0
        )
        total = int(
            usage.get("total_tokens")
            or usage.get("total_token_count")
            or prompt + completion
        )
        return max(0, prompt), max(0, completion), max(0, total)

    def _llm_reported_model(result: Any, fallback: str) -> str:
        metadata = getattr(result, "response_metadata", {}) or {}
        if isinstance(metadata, dict):
            for key in ("model_name", "model", "model_id"):
                value = str(metadata.get(key) or "").strip()
                if value:
                    return value
        return fallback

    @app.post("/api/reports/{teacher}/ai-edit")
    async def ai_edit_report(request: Request, teacher: str) -> dict[str, Any]:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        payload = await _json_or_form(request)
        content = str(payload.get("content") or "")
        instruction = str(payload.get("instruction") or "").strip()
        if not content.strip():
            raise HTTPException(status_code=400, detail="当前报告不能为空")
        if not instruction:
            raise HTTPException(status_code=400, detail="请填写修改要求")
        if len(instruction) > 4000:
            raise HTTPException(status_code=400, detail="修改要求过长")
        if not os.getenv("OPENAI_API_KEY", "").strip():
            raise HTTPException(status_code=503, detail="服务端未配置模型 API")
        author = _current_author(request)
        started = time.monotonic()
        quota = max(0, int(getattr(cfg, "ai_edit_monthly_quota", 0) or 0))
        month_started = month_start_epoch()
        used_before = cfg.ai_usage.count_for_user(author, since=month_started)
        if quota and used_before >= quota:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"本月 AI 协同修改额度已用完（{used_before}/{quota}），"
                    "请联系管理员调整额度"
                ),
            )
        configured_model = (
            os.getenv("LLM_MODEL_FRONT", "").strip()
            or os.getenv("LLM_MODEL", "").strip()
        )
        history_lines: list[str] = []
        raw_history = payload.get("history")
        if isinstance(raw_history, list):
            for item in raw_history[-10:]:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "").strip().lower()
                text = str(item.get("content") or "").strip()
                if role in ("user", "assistant") and text:
                    history_lines.append(
                        f"{'用户' if role == 'user' else 'AI'}: {text[:1200]}"
                    )
        try:
            from .llm import create_front_llm
            import difflib

            context = build_skill_context(
                teacher,
                cfg.workspace,
                max_chars=40_000,
                include_report=False,
            )
            # 人工协同编辑固定走前置高性价比模型（生产配置为 Luna），
            # 不占用最终成文模型，兼顾速度与成本。
            llm = create_front_llm()
            system = (
                "You are a meticulous co-editor of an official academic profile "
                "report. Use only the facts in the supplied SKILL MATERIALS and "
                "current report. Preserve the report's official, third-person "
                "style, [^n] citations, section order, the verbatim "
                "'教授寄语' section, and the '附录：教师提交原文'. Do not invent "
                "facts, titles, authors, DOIs, metrics, awards, or affiliations. "
                "Return ONLY the complete revised Markdown report, starting with "
                "'# '. Do not wrap it in code fences."
            )
            user = (
                "SKILL MATERIALS:\n"
                + context
                + "\n\nCURRENT REPORT:\n"
                + content
                + (
                    "\n\nCONVERSATION SO FAR:\n" + "\n".join(history_lines)
                    if history_lines
                    else ""
                )
                + "\n\nUSER EDIT INSTRUCTION:\n"
                + instruction
                + "\n\nRewrite the complete report now."
            )
            result = llm.invoke([("system", system), ("human", user)])
            text = getattr(result, "content", result)
            if isinstance(text, list):
                text = "".join(
                    str(item.get("text") if isinstance(item, dict) else item)
                    for item in text
                )
            text = str(text or "").strip()
            text = re.sub(r"^```(?:markdown)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
            if not text.startswith("# ") or "## " not in text:
                raise ValueError("模型返回的报告格式不完整")
            diff_text = "".join(
                difflib.unified_diff(
                    content.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    fromfile="current",
                    tofile="ai",
                    lineterm="\n",
                )
            )
            if len(diff_text) > 200_000:
                diff_text = diff_text[:200_000] + "\n...（差异过长，已截断）"
            prompt_tokens, completion_tokens, total_tokens = _llm_usage_counts(
                result
            )
            model_name = _llm_reported_model(result, configured_model)
            duration_ms = round((time.monotonic() - started) * 1000)
            try:
                cfg.ai_usage.record(
                    author,
                    teacher=teacher,
                    action="report_edit",
                    model=model_name,
                    status="success",
                    prompt_chars=len(content) + len(instruction),
                    output_chars=len(text),
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    duration_ms=duration_ms,
                )
            except Exception:
                logger.exception("记录 AI 使用量失败")
            used_after = cfg.ai_usage.count_for_user(author, since=month_started)
            cfg.auth.audit_event(
                "report_ai_edit",
                author,
                _client_ip(request),
                teacher=teacher,
                chars=len(text),
                model=model_name,
                total_tokens=total_tokens,
                duration_ms=duration_ms,
            )
            return {
                "teacher": teacher,
                "content": text,
                "diff": diff_text,
                "model": model_name,
                "usage": {
                    "used": used_after,
                    "quota": quota,
                    "remaining": max(0, quota - used_after) if quota else None,
                },
            }
        except HTTPException:
            raise
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000)
            try:
                cfg.ai_usage.record(
                    author,
                    teacher=teacher,
                    action="report_edit",
                    model=configured_model,
                    status="failed",
                    prompt_chars=len(content) + len(instruction),
                    duration_ms=duration_ms,
                    error=str(exc),
                )
            except Exception:
                logger.exception("记录 AI 使用失败次数时出错")
            logger.exception("AI report edit failed")
            raise HTTPException(status_code=502, detail=f"AI 修改失败: {exc}") from exc

    @app.get("/api/teachers/{teacher}/skill")
    def download_teacher_skill(request: Request, teacher: str) -> Response:
        _require_report_editor(request)
        cfg = _settings(request)
        teacher = _review_teacher_or_404(cfg, teacher)
        try:
            data, filename, manifest = build_teacher_skill(
                teacher, cfg.workspace
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Skill build failed")
            raise HTTPException(status_code=500, detail=f"Skill 打包失败: {exc}") from exc
        cfg.auth.audit_event(
            "skill_downloaded",
            _current_author(request),
            _client_ip(request),
            teacher=teacher,
            files=len(manifest.get("files") or []),
        )
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    "attachment; filename=\"check-mentor-skill.zip\"; "
                    f"filename*=UTF-8''{quote(filename)}"
                ),
                "Cache-Control": "no-store",
            },
        )

    # ------------------------------------------------------------------
    # 管理员：账号创建与登录控制
    # ------------------------------------------------------------------

    @app.get("/api/admin/users")
    def admin_list_users(request: Request) -> dict[str, Any]:
        _require_admin(request, "仅管理员可以管理账号")
        users = _settings(request).auth.list_users()
        return {"users": users, "count": len(users)}

    @app.post("/api/admin/users")
    async def admin_create_user(request: Request) -> JSONResponse:
        _require_admin(request, "仅管理员可以管理账号")
        cfg = _settings(request)
        payload = await _json_or_form(request)
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        role = str(payload.get("role") or "editor").strip().lower()
        if role not in ("editor", "admin"):
            raise HTTPException(status_code=400, detail="角色只能是 editor 或 admin")
        try:
            user = cfg.auth.create_user(
                username,
                password,
                role="admin" if role == "admin" else "user",
                can_edit=role == "editor",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        cfg.auth.audit_event(
            "admin_user_created",
            _current_author(request),
            _client_ip(request),
            target=user.username,
            role=role,
        )
        return JSONResponse(
            {
                "id": user.id,
                "username": user.username,
                "role": user.role,
                "can_edit": user.can_edit,
            },
            status_code=201,
        )

    @app.post("/api/admin/users/{username}/password")
    async def admin_set_user_password(request: Request, username: str) -> dict[str, Any]:
        _require_admin(request, "仅管理员可以管理账号")
        cfg = _settings(request)
        payload = await _json_or_form(request)
        try:
            cfg.auth.set_password(username, str(payload.get("password") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        cfg.auth.audit_event(
            "admin_password_reset",
            _current_author(request),
            _client_ip(request),
            target=username,
        )
        return {"status": "ok", "username": username}

    @app.post("/api/admin/users/{username}/disabled")
    async def admin_set_user_disabled(request: Request, username: str) -> dict[str, Any]:
        _require_admin(request, "仅管理员可以管理账号")
        cfg = _settings(request)
        if username == _current_author(request):
            raise HTTPException(status_code=400, detail="不能禁用当前登录账号")
        payload = await _json_or_form(request)
        disabled = bool(payload.get("disabled"))
        try:
            cfg.auth.set_disabled(username, disabled)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        cfg.auth.audit_event(
            "admin_user_disabled" if disabled else "admin_user_enabled",
            _current_author(request),
            _client_ip(request),
            target=username,
        )
        return {"status": "ok", "username": username, "disabled": disabled}

    @app.delete("/api/admin/users/{username}")
    def admin_delete_user(request: Request, username: str) -> dict[str, Any]:
        _require_admin(request, "仅管理员可以管理账号")
        cfg = _settings(request)
        if username == _current_author(request):
            raise HTTPException(status_code=400, detail="不能删除当前登录账号")
        users = cfg.auth.list_users()
        target = next((item for item in users if item["username"] == username), None)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        if target.get("role") == "admin":
            admins = [
                item for item in users
                if item.get("role") == "admin" and not item.get("disabled")
            ]
            if len(admins) <= 1:
                raise HTTPException(status_code=400, detail="不能删除最后一个管理员")
        try:
            cfg.auth.delete_user(username)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            cfg.ai_usage.delete_for_user(username)
        except Exception:
            logger.exception("删除账号 AI 使用记录失败: %s", username)
        cfg.auth.audit_event(
            "admin_user_deleted",
            _current_author(request),
            _client_ip(request),
            target=username,
        )
        return {"status": "ok", "username": username}

    return app
