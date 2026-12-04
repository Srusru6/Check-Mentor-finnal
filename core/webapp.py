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
from .auto_report import regenerate_report, run_pdf_report
from .dashboard import build_dashboard
from .homepage import (
    HOMEPAGE_CONTENT_FILENAME,
    HOMEPAGE_SUFFIX,
    build_homepage,
    list_homepage_teachers,
)
from .review import SNAPSHOT_FILENAME, build_review
from .review_changes import ReviewChangeError, ReviewChangeStore
from .review_comments import ReviewCommentStore
from .report_writer import teacher_display_name
from .teacher_delete import delete_teacher_profile
from .teacher_departments import load_teacher_departments
from .teacher_status import TeacherStatusStore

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
_PUBLIC_PATHS = frozenset({"/healthz", "/login", "/favicon.ico"})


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
    teacher_status: TeacherStatusStore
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
    if request.url.path in _PUBLIC_PATHS:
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
    if path in _PUBLIC_PATHS:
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


# 共享审核账号只能访问报告、主页、Dashboard、对比页与审核意见/修改建议接口。
_REVIEWER_GET_EXACT = {"/", "/api/teachers"}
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
        return "审核员"
    role = str(getattr(user, "role", "") or "")
    return {"admin": "管理员", "user": "用户"}.get(role, role)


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
    """审核员与管理员可以查看提交文件、上传记录。"""
    return _is_reviewer(getattr(request.state, "user", None)) or _is_admin(
        request, settings
    )


def _require_staff(request: Request) -> None:
    if not _is_staff(request, _settings(request)):
        raise HTTPException(
            status_code=403, detail="仅审核员和管理员可以查看上传文件与记录"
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
        content = (
            homepage_content.get("content")
            if isinstance(homepage_content.get("content"), dict)
            else {}
        )
        areas = [
            str(item.get("name"))
            for item in content.get("research_areas") or []
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if not areas:
            bohrium = _load_json_file(data_root / "bohrium_profile.json")
            areas = [
                str(item)
                for item in bohrium.get("research_directions") or []
                if str(item).strip()
            ][:4]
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
        mapped_department = departments.get(name, "").strip()
        affiliation = mapped_department or str(
            content.get("affiliation")
            or homepage_content.get("affiliation")
            or ""
        )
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
                "department": mapped_department or affiliation,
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

_INDEX_CSS = """
:root{--ink:#14203a;--muted:#64708a;--line:#e4e9f2;--bg:#f4f6fb;--card:#fff;
--accent:#3056d3;--green:#0e9f8a;--warm:#e08b2d;--danger:#c93c4b;
--radius:18px;--shadow:0 10px 30px rgba(20,32,58,.07)}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.6;
font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.hero{background:radial-gradient(1200px 400px at 15% -10%,#2c4bb3 0,transparent 60%),
radial-gradient(900px 380px at 88% 0,#0e9f8a 0,transparent 52%),
linear-gradient(135deg,#0f172a 0,#172554 100%);color:#fff;padding:46px clamp(20px,6vw,76px) 40px}
.eyebrow{font-size:12px;letter-spacing:.22em;text-transform:uppercase;color:#9fb4ef;font-weight:700}
.hero h1{margin:8px 0 6px;font-size:clamp(30px,4.4vw,46px)}
.hero p{margin:0;color:#c8d6ff;max-width:760px}
.hero .status{display:inline-flex;align-items:center;gap:8px;margin-top:16px;font-size:13px;color:#dbe4ff}
.dot{width:9px;height:9px;border-radius:50%;background:#3cc7b0;box-shadow:0 0 0 4px rgba(60,199,176,.18)}
main{max-width:1180px;margin:0 auto;padding:30px clamp(16px,4vw,34px) 60px}
.grid{display:grid;grid-template-columns:1.05fr .95fr;gap:18px;align-items:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
padding:22px;box-shadow:var(--shadow)}
.card h2{margin:0 0 4px;font-size:19px}.card .sub{color:var(--muted);font-size:13px;margin-bottom:16px}
.drop{border:2px dashed #cbd6ee;border-radius:14px;padding:26px 18px;text-align:center;
background:#f9fbff;cursor:pointer;transition:.15s ease}
.drop:hover,.drop.drag{border-color:var(--accent);background:#f1f5ff}
.drop b{display:block;font-size:15px;margin-bottom:4px}.drop span{color:var(--muted);font-size:13px}
.field{display:grid;gap:6px;margin-top:14px}.field label{font-size:13px;color:var(--muted);font-weight:600}
input[type=text],select{border:1px solid var(--line);border-radius:10px;padding:10px 12px;
font:inherit;background:#fff;color:var(--ink);width:100%}
input[type=text]:focus,select:focus{outline:2px solid rgba(48,86,211,.2);border-color:var(--accent)}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}.row>*{flex:1;min-width:150px}
.check{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:13px;margin-top:14px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:11px 18px;
border-radius:10px;border:0;background:var(--accent);color:#fff;font:inherit;font-weight:700;
cursor:pointer;transition:.15s ease}.btn:hover{filter:brightness(1.08)}
.btn:disabled{opacity:.55;cursor:not-allowed}.btn.ghost{background:#eef2ff;color:#2c4bb3}
.btn.danger{background:#fde9ec;color:#a52332}
.btn.small{padding:7px 12px;font-size:12.5px;border-radius:8px}
.form-actions{margin-top:16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.job{margin-top:18px;border:1px solid var(--line);border-radius:14px;padding:16px;background:#fbfcff}
.job[hidden]{display:none}.job-head{display:flex;justify-content:space-between;gap:12px;align-items:center}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:11.5px;font-weight:800;
letter-spacing:.03em;background:#eef2ff;color:#3353c7}
.pill.queued{background:#fdf1e2;color:#a46210}.pill.running{background:#e8f0ff;color:#2c4bb3}
.pill.success{background:#e6f7f3;color:#0b7f6f}.pill.failed{background:#fde9ec;color:#a52332}
.job h3{margin:0;font-size:15px}.job p{margin:8px 0 0;font-size:13px;color:var(--muted);word-break:break-word}
.job .links{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
.token{margin-top:16px;font-size:13px;color:var(--muted)}
.token summary{cursor:pointer;font-weight:700;color:var(--ink)}
.token .row{margin-top:10px}
.account{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
margin:0 0 14px;padding:10px 14px;border:1px solid var(--line);border-radius:12px;background:#fbfcff;font-size:13px}
.account form{margin:0}
.notice{margin-top:12px;padding:10px 13px;border-radius:10px;background:#fff8eb;color:#8a5a12;font-size:12.5px}
.section-head{display:flex;justify-content:space-between;align-items:baseline;gap:12px;margin:34px 0 12px}
.section-head h2{margin:0;font-size:22px}.section-head .hint{color:var(--muted);font-size:13px}
.table-wrap{overflow-x:auto;background:#fff;border:1px solid var(--line);border-radius:var(--radius);
box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th,td{text-align:left;padding:13px 14px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-size:11.5px;text-transform:uppercase;letter-spacing:.05em}
tbody tr:hover{background:#f8faff}tbody tr:last-child td{border-bottom:0}
.teacher{font-weight:700}.muted{color:var(--muted);font-size:12.5px}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;margin-right:4px}
.badge.ok{background:#e6f7f3;color:#0b7f6f}.badge.no{background:#f1f3f8;color:#8b95a8}
.actions{display:flex;gap:8px;flex-wrap:wrap}
.empty{padding:26px;text-align:center;color:var(--muted)}
#reviewer-home{display:none}
body[data-reviewer="1"] #upload-area{display:none}
body[data-reviewer="1"] #reviewer-home{display:block}
body[data-reviewer="1"] #queue-section,
body[data-reviewer="1"] #queue-card,
body[data-reviewer="1"] #pending-head,
body[data-reviewer="1"] #pending-wrap{display:none}
.queue-card{padding:18px 20px}
.queue-summary{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
.queue-summary .pill b{margin-left:4px}
.queue-card .table-wrap{box-shadow:none;margin-top:10px}
.queue-card th,.queue-card td{padding:10px 12px}
.queue-pos{font-weight:800;color:#3353c7;white-space:nowrap}
.queue-file{max-width:230px;word-break:break-all;color:var(--muted);font-size:12.5px}
.queue-error{color:var(--danger);font-size:12px;word-break:break-word;max-width:280px}
.recent{margin-top:14px}
.recent summary{cursor:pointer;font-weight:700;font-size:13px;color:var(--ink)}
.field.disabled{opacity:.55}
.mode-hint{font-size:12px;color:var(--muted);margin-top:6px}
footer{max-width:1180px;margin:0 auto;padding:0 34px 46px;color:var(--muted);font-size:12.5px}
.home-panel{margin-top:24px}
.home-head{display:flex;justify-content:space-between;align-items:flex-end;gap:14px;flex-wrap:wrap;margin-bottom:14px}
.home-head h2{margin:0;font-size:24px;letter-spacing:-.01em}
.home-head p{margin:4px 0 0;color:var(--muted);font-size:13px}
.home-tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px}
.home-tools input{flex:1;min-width:200px;max-width:380px}
.home-stats{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.home-stat{background:#fff;border:1px solid var(--line);border-radius:12px;padding:9px 14px;
font-size:12px;color:var(--muted);box-shadow:var(--shadow)}
.home-stat b{display:block;font-size:19px;color:var(--ink);line-height:1.2;margin-bottom:1px}
.home-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:16px}
.home-group-title{grid-column:1/-1;display:flex;align-items:center;gap:10px;margin:18px 0 0;
padding-bottom:7px;border-bottom:1px solid var(--line);font-size:14px;color:#1b2946;letter-spacing:.02em}
.home-group-title:first-child{margin-top:0}
.home-group-title .hint{margin-left:auto;font-weight:400}
.home-card{background:#fff;border:1px solid var(--line);border-radius:16px;padding:18px 18px 15px;
box-shadow:var(--shadow);display:flex;flex-direction:column;gap:11px;
transition:transform .15s ease,box-shadow .15s ease}
.home-card:hover{transform:translateY(-2px);box-shadow:0 18px 38px rgba(20,32,58,.12)}
.home-card-top{display:flex;gap:12px;align-items:flex-start}
.home-avatar{width:46px;height:46px;border-radius:14px;display:grid;place-items:center;flex:0 0 auto;
background:linear-gradient(135deg,#3056d3,#0e9f8a);color:#fff;font-size:18px;font-weight:800;
box-shadow:0 8px 18px rgba(48,86,211,.22)}
.home-card h3{margin:0;font-size:17px;line-height:1.3}
.home-card h3 a{color:var(--ink)}
.home-aff{margin:2px 0 0;color:var(--muted);font-size:12px}
.home-status{margin-left:auto}
.home-tagline{margin:0;color:#3c4a64;font-size:13px;min-height:38px;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.home-tags{display:flex;gap:6px;flex-wrap:wrap}
.home-tag{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:700;
background:#eef2ff;color:#3353c7;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.home-card-foot{margin-top:auto;padding-top:11px;border-top:1px solid var(--line);
display:flex;gap:12px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:12px}
.home-card-foot .actions{margin-left:auto}
.home-empty{grid-column:1/-1;background:#fff;border:1px dashed #cbd6ee;border-radius:16px;
padding:30px;text-align:center;color:var(--muted)}
body[data-admin="0"] .admin-only{display:none!important}
@media(max-width:860px){.grid{grid-template-columns:1fr}}

/* ============================================================
   Editorial dark theme — original implementation.
   Layout language: full-bleed serif hero, quiet motion, thin rules.
   ============================================================ */
:root{
  --ink:#f3efe6;--muted:#98938a;--line:rgba(243,239,230,.15);
  --bg:#050505;--card:#0b0b0c;--accent:#f3efe6;--green:#9fc4b5;
  --warm:#c9a46b;--danger:#d98585;--radius:22px;
  --shadow:0 40px 90px rgba(0,0,0,.45);
  --serif:"Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans:"Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
}
html{scroll-behavior:smooth;scrollbar-color:rgba(243,239,230,.3) #050505}
[id]{scroll-margin-top:96px}
::selection{background:#f3efe6;color:#050505}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:15px;-webkit-font-smoothing:antialiased}
a{color:var(--ink);text-decoration:none}
a:hover{text-decoration:none}
.bg-canvas{position:fixed;inset:0;width:100%;height:100%;z-index:0;pointer-events:none;opacity:.55}
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:radial-gradient(900px 620px at 12% 0%,rgba(255,255,255,.07),transparent 68%),
  radial-gradient(720px 520px at 88% 18%,rgba(201,164,107,.06),transparent 66%),
  linear-gradient(180deg,#050505 0%,#070707 100%)}
main,.hero,.site-bar,footer{position:relative;z-index:1}
.site-bar{position:fixed;top:0;left:0;right:0;z-index:50;display:flex;align-items:center;justify-content:space-between;
  gap:20px;padding:24px clamp(20px,5vw,72px);transition:padding .4s ease,background .4s ease,border-color .4s ease;
  border-bottom:1px solid transparent}
.site-bar.is-scrolled{padding-top:14px;padding-bottom:14px;background:rgba(5,5,5,.82);
  backdrop-filter:blur(18px);border-bottom-color:var(--line)}
.site-logo{font-family:var(--serif);font-size:15px;letter-spacing:.14em;color:var(--ink)}
.site-logo span{opacity:.4;margin:0 8px}
.site-nav{display:flex;gap:clamp(14px,2vw,30px);font-size:10.5px;letter-spacing:.18em;
  text-transform:uppercase;color:var(--muted)}
.site-nav a{position:relative;padding:4px 0;color:inherit}
.site-nav a::after{content:"";position:absolute;left:0;bottom:0;width:100%;height:1px;background:var(--ink);
  transform:scaleX(0);transform-origin:right;transition:transform .45s cubic-bezier(.2,.7,.2,1)}
.site-nav a:hover{color:var(--ink)}.site-nav a:hover::after{transform:scaleX(1);transform-origin:left}
.hero{min-height:100svh;display:flex;flex-direction:column;justify-content:center;background:none;
  color:var(--ink);padding:150px clamp(20px,6vw,84px) 100px;overflow:hidden}
.hero::before{content:"";position:absolute;width:60vw;height:60vw;max-width:760px;max-height:760px;
  right:-16vw;top:-18vw;border-radius:50%;pointer-events:none;
  background:radial-gradient(circle at 50% 50%,rgba(255,255,255,.09),rgba(255,255,255,0) 65%);
  filter:blur(10px);animation:orbDrift 18s ease-in-out infinite alternate}
.hero::after{content:"";position:absolute;left:-14vw;bottom:-24vw;width:52vw;height:52vw;
  max-width:640px;max-height:640px;border-radius:50%;pointer-events:none;
  background:radial-gradient(circle at 50% 50%,rgba(201,164,107,.08),rgba(201,164,107,0) 68%);
  background-size:auto;mask-image:none;-webkit-mask-image:none;
  filter:blur(12px);animation:orbDrift 22s ease-in-out infinite alternate-reverse}
.hero>.eyebrow,.hero>h1,.hero>p,.hero>.status{position:relative;z-index:2}
.hero .eyebrow{font-size:10.5px;letter-spacing:.28em;font-weight:500;color:var(--muted)}
.hero h1{font-family:var(--serif);font-weight:400;font-size:clamp(52px,9.2vw,124px);line-height:.92;
  letter-spacing:-.045em;margin:18px 0 26px;max-width:1160px}
.hero p{max-width:640px;color:var(--muted);font-size:clamp(13.5px,1.15vw,16px);line-height:1.95;margin:0}
.hero .status{display:inline-flex;gap:10px;align-items:center;margin-top:30px;font-size:10.5px;
  letter-spacing:.18em;text-transform:uppercase;color:var(--muted)}
.dot{width:6px;height:6px;border-radius:50%;background:var(--warm);
  box-shadow:0 0 0 0 rgba(201,164,107,.5);animation:statusPulse 2.6s ease-out infinite}
.hero-scroll{position:absolute;left:clamp(20px,6vw,84px);bottom:34px;display:flex;align-items:center;gap:12px;
  font-size:9px;letter-spacing:.3em;text-transform:uppercase;color:var(--muted);z-index:2}
.hero-scroll i{display:block;width:58px;height:1px;background:linear-gradient(90deg,var(--muted),transparent);
  transform-origin:left;animation:scrollLine 2.8s ease-in-out infinite}
.hero-scroll::before{content:"";display:block;width:1px;height:36px;
  background:linear-gradient(180deg,transparent,var(--muted));animation:scrollDrop 2.8s ease-in-out infinite}
main{max-width:1280px;margin:0 auto;padding:0 clamp(18px,5vw,40px) 90px;counter-reset:section}
.card,.table-wrap,.queue-card{background:linear-gradient(165deg,rgba(255,255,255,.045),rgba(255,255,255,.012));
  border:1px solid var(--line);box-shadow:0 30px 70px rgba(0,0,0,.28);border-radius:var(--radius);
  backdrop-filter:blur(10px)}
.card{padding:clamp(22px,2.6vw,34px)}
.card h2,.card h3{font-family:var(--serif);font-weight:400;letter-spacing:-.01em}
.card h2{font-size:clamp(22px,2.4vw,30px)}
.card .sub{color:var(--muted);font-size:12.5px;line-height:1.8}
.home-panel{margin-top:0;padding-top:20px}
.home-head h2{font-family:var(--serif);font-size:clamp(32px,4.4vw,58px);font-weight:400;letter-spacing:-.03em}
.home-head p{color:var(--muted);font-size:12px;letter-spacing:.04em}
.home-head .hint,.section-head .hint{color:var(--muted);font-size:10.5px;letter-spacing:.16em;text-transform:uppercase}
.home-stats{gap:0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);margin:26px 0 24px}
.home-stat{background:none;border:0;border-right:1px solid var(--line);border-radius:0;box-shadow:none;
  padding:18px 22px;flex:1;min-width:130px}
.home-stat:last-child{border-right:0}
.home-stat b{font-family:var(--serif);font-size:clamp(30px,3vw,42px);font-weight:400;color:var(--ink);line-height:1}
.home-tools{margin:22px 0 10px}
.home-tools input{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:999px;
  color:var(--ink);padding:13px 20px;font-size:13px}
.home-tools input::placeholder{color:var(--muted)}
.home-grid{gap:18px}
.home-group-title{font-family:var(--serif);font-size:clamp(22px,2.6vw,34px);font-weight:400;color:var(--ink);
  margin:38px 0 4px;padding-bottom:14px;border-bottom:1px solid var(--line);letter-spacing:-.02em}
.home-group-title:first-child{margin-top:6px}
.home-group-title .hint{font-family:var(--sans);font-size:9.5px;letter-spacing:.2em;
  text-transform:uppercase;color:var(--muted)}
.home-card{background:linear-gradient(180deg,rgba(255,255,255,.045),rgba(255,255,255,.012));
  border:1px solid var(--line);border-radius:20px;padding:24px;box-shadow:none;position:relative;
  overflow:hidden;animation:cardIn .8s cubic-bezier(.19,1,.22,1) backwards;
  transition:transform .5s cubic-bezier(.2,.7,.2,1),border-color .5s,box-shadow .5s}
.home-card::before{content:"";position:absolute;left:24px;right:24px;top:0;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.5),transparent);
  opacity:0;transition:opacity .5s}
.home-card:hover{transform:translateY(-7px);border-color:rgba(243,239,230,.34);
  box-shadow:0 34px 70px rgba(0,0,0,.48)}
.home-card:hover::before{opacity:1}
.home-avatar{width:46px;height:46px;border-radius:50%;background:transparent;border:1px solid var(--line);
  color:var(--ink);font-family:var(--serif);font-size:20px;box-shadow:none}
.home-card h3{font-family:var(--serif);font-size:23px;font-weight:400;letter-spacing:-.01em}
.home-card h3 a{color:var(--ink)}
.home-aff,.home-card-foot{color:var(--muted);font-size:11px;letter-spacing:.05em}
.home-tagline{color:#c9c5bc;font-size:13px;line-height:1.8;min-height:46px}
.home-tag{background:transparent;border:1px solid var(--line);color:var(--muted);font-weight:500;
  font-size:10px;letter-spacing:.05em;padding:4px 10px}
.home-card-foot{border-top-color:var(--line)}
.home-empty{background:rgba(255,255,255,.02);border:1px dashed var(--line);color:var(--muted);border-radius:20px}
.badge{border-radius:999px;font-weight:500;letter-spacing:.05em}
.badge.ok{background:rgba(159,196,181,.12);color:#b9d6cb}
.badge.no{background:rgba(255,255,255,.05);color:var(--muted)}
.pill{background:rgba(255,255,255,.06);color:var(--muted);font-weight:500;letter-spacing:.08em}
.pill.queued{background:rgba(201,164,107,.12);color:#d8b77e}
.pill.running{background:rgba(243,239,230,.1);color:var(--ink)}
.pill.success{background:rgba(159,196,181,.12);color:#b9d6cb}
.pill.failed{background:rgba(217,133,133,.12);color:#e3a3a3}
.drop{background:rgba(255,255,255,.018);border:1px dashed rgba(243,239,230,.28);border-radius:16px;
  transition:background .3s,border-color .3s}
.drop:hover,.drop.drag{border-color:var(--ink);background:rgba(255,255,255,.05)}
.drop b{font-family:var(--serif);font-size:20px;font-weight:400}
.drop span{color:var(--muted);font-size:11.5px;letter-spacing:.08em}
.field label{color:var(--muted);font-size:10.5px;letter-spacing:.12em;text-transform:uppercase;font-weight:500}
input[type=text],select{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:10px;
  color:var(--ink);padding:12px 14px}
input[type=text]:focus,select:focus{outline:1px solid var(--ink);border-color:var(--ink)}
select option{background:#0b0b0c;color:var(--ink)}
.check{color:var(--muted);font-size:12px}
.btn{background:rgba(243,239,230,.08);color:var(--ink);border:1px solid var(--line);
  border-radius:999px;font-weight:600;letter-spacing:.04em;
  padding:12px 22px;transition:transform .3s,background .3s,border-color .3s}
.btn:hover{background:rgba(243,239,230,.16);border-color:rgba(243,239,230,.34);
  filter:none;transform:translateY(-1px)}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
.btn.ghost:hover{background:rgba(255,255,255,.06)}
.btn.danger{background:rgba(217,133,133,.12);color:#e3a3a3;border:1px solid rgba(217,133,133,.3)}
.btn.small{padding:7px 14px;font-size:11px;letter-spacing:.06em}
.job{background:rgba(255,255,255,.02);border:1px solid var(--line);border-radius:14px}
.job p{color:var(--muted)}
.account{background:rgba(255,255,255,.02);border:1px solid var(--line);border-radius:14px;color:var(--muted)}
.account a{color:var(--ink)}
.notice{background:rgba(201,164,107,.08);border:1px solid rgba(201,164,107,.22);color:#d8b77e}
.section-head{margin:72px 0 20px;align-items:flex-end;border-bottom:1px solid var(--line);padding-bottom:16px}
.section-head h2{font-family:var(--serif);font-size:clamp(30px,4vw,52px);font-weight:400;
  letter-spacing:-.03em;line-height:1}
.section-head h2::before{display:block;counter-increment:section;content:"0" counter(section);
  font-family:var(--sans);font-size:9px;letter-spacing:.24em;color:var(--muted);margin-bottom:12px}
table{font-size:12.5px}
th{color:var(--muted);font-size:9.5px;letter-spacing:.18em;text-transform:uppercase;
  border-bottom:1px solid var(--line)}
td{border-bottom:1px solid rgba(243,239,230,.08);color:#d7d3ca}
tbody tr:hover{background:rgba(255,255,255,.03)}
.teacher{font-family:var(--serif);font-weight:400;font-size:16px}
.muted{color:var(--muted)}
.queue-pos{color:var(--warm)}.queue-file,.queue-error{color:var(--muted)}
.recent summary,.token summary{color:var(--ink)}
footer{max-width:1280px;margin:70px auto 0;border-top:1px solid var(--line);
  color:var(--muted);font-size:10.5px;letter-spacing:.08em;padding:30px clamp(18px,5vw,40px) 50px}
.split-title .char{display:inline-block;opacity:0;transform:translateY(1.05em);
  animation:charRise 1s cubic-bezier(.19,1,.22,1) forwards;animation-delay:calc(var(--i)*55ms)}
[data-reveal]{opacity:0;transform:translateY(26px);
  transition:opacity .9s cubic-bezier(.2,.7,.2,1),transform .9s cubic-bezier(.2,.7,.2,1)}
[data-reveal].is-visible{opacity:1;transform:none}
@keyframes charRise{to{opacity:1;transform:translateY(0)}}
@keyframes cardIn{from{opacity:0;transform:translateY(22px)}to{opacity:1;transform:none}}
@keyframes orbDrift{from{transform:translate3d(0,0,0) scale(1)}to{transform:translate3d(-4vw,3vw,0) scale(1.08)}}
@keyframes statusPulse{0%{box-shadow:0 0 0 0 rgba(201,164,107,.45)}70%{box-shadow:0 0 0 12px rgba(201,164,107,0)}100%{box-shadow:0 0 0 0 rgba(201,164,107,0)}}
@keyframes scrollLine{0%,100%{transform:scaleX(.3);opacity:.4}50%{transform:scaleX(1);opacity:1}}
@keyframes scrollDrop{0%{transform:scaleY(.2);opacity:.2}50%{transform:scaleY(1);opacity:1}100%{transform:scaleY(.2);opacity:.2}}
@media(max-width:860px){
  .site-nav{display:none}
  .hero{padding-top:120px;min-height:88svh}
  .hero h1{font-size:clamp(44px,13vw,72px)}
  .home-stat{flex:1 1 45%;border-right:0;border-bottom:1px solid var(--line)}
  .home-stat:nth-child(odd){border-right:1px solid var(--line)}
  main{padding-left:16px;padding-right:16px}
  .section-head h2{font-size:30px}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.001ms!important;animation-iteration-count:1!important;
    transition-duration:.001ms!important}
  [data-reveal]{opacity:1;transform:none}
}

"""

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="__CSRF__">
<title>Check-Mentor · 导师主页</title>
<style>__CSS__</style>
</head>
<body data-auth-mode="__AUTH_MODE__" data-reviewer="__IS_REVIEWER__" data-admin="__IS_ADMIN__">
<canvas id="bg-canvas" class="bg-canvas" aria-hidden="true"></canvas>
<header class="site-bar" id="site-bar">
  <a class="site-logo" href="/">CHECK<span>—</span>MENTOR</a>
  <nav class="site-nav" aria-label="页面导航">
    <a href="#home">主页</a>
    <a href="#upload-area">生成</a>
    <a href="#queue-section">队列</a>
    <a href="#teachers">教师</a>
  </nav>
</header>
<header class="hero">
  <div class="eyebrow">CHECK-MENTOR · FACULTY HOMEPAGES</div>
  <h1 class="split-title">导师主页与学术画像</h1>
  <p>__HERO_TEXT__</p>
  <div class="status"><span class="dot"></span>服务运行中</div>
  <div class="hero-scroll"><i></i><span>Scroll to explore</span></div>
</header>
<main>
  <section class="home-panel" id="home">
    <div class="home-head">
      <div>
        <h2>导师主页</h2>
        <p>非官方 AI 介绍主页 · 可包含公开网络信息 · 与官方报告分开生成</p>
      </div>
      <span class="hint" id="home-hint">加载中…</span>
    </div>
    <div class="home-stats">
      <span class="home-stat"><b id="home-teacher-count">0</b>位导师</span>
      <span class="home-stat"><b id="home-approved-count">0</b>位已通过</span>
      <span class="home-stat"><b id="home-paper-count">0</b>篇论文</span>
      <span class="home-stat"><b id="home-built-count">0</b>个主页已生成</span>
    </div>
    <div class="home-tools">
      <input id="home-search" type="text" placeholder="按姓名 / 院系 / 研究方向筛选导师">
      <button class="btn ghost small admin-only" id="rebuild-homepages" type="button">重建全部主页</button>
    </div>
    <div class="home-grid" id="home-grid">
      <div class="home-empty">加载中…</div>
    </div>
  </section>

  <div class="grid" style="margin-top:28px">
    <section class="card">
      <div id="upload-area">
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
      </div>
      <div id="reviewer-home">
        <h2>审核入口</h2>
        <div class="sub">选择下方教师查看报告与提交对比，并提交审核意见或修改建议；修改建议需管理员审核通过后才会写入报告。</div>
      </div>
      __ACCOUNT_BLOCK__
    </section>

    <section class="card">
      <h2>学术画像报告服务能力</h2>
      <div class="sub">从原始论文到非官方主页与官方报告，两条流程独立完成。</div>
      <div class="job" style="margin-top:0">
        <h3>1 · 原文优先</h3>
        <p>PDF 自动转 Markdown；只有 DOI / arXiv 时自动获取开放全文，再基于原文分析。</p>
      </div>
      <div class="job">
        <h3>2 · 教师要求最高优先级</h3>
        <p>提交包中的研究方向、招生期望会注入全部分析提示词，论文信息作为事实依据。</p>
      </div>
      <div class="job">
        <h3>3 · 个人主页 + 官方报告</h3>
        <p>AI 基于提交材料与公开信息生成非官方个人主页；官方报告独立生成，仅陈述研究事实，不评价教师本人。</p>
      </div>
    </section>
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

  <div class="section-head" id="pending-head" hidden>
    <h2>待审核修改</h2>
    <span class="hint" id="pending-hint"></span>
  </div>
  <div class="table-wrap" id="pending-wrap" hidden>
    <table>
      <thead><tr><th>教师</th><th>提交人</th><th>方式</th><th>内容摘要</th><th>提交时间</th><th>操作</th></tr></thead>
      <tbody id="pending-body"></tbody>
    </table>
  </div>

  <div class="section-head" id="teachers">
    <h2>已有教师画像</h2>
    <span class="hint" id="teacher-hint">加载中…</span>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>教师</th><th>状态</th><th>论文</th><th>更新时间</th><th>产物</th><th>操作</th></tr></thead>
      <tbody id="teacher-body"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>
</main>
<footer>Check-Mentor · 本页面不加载外部字体、脚本或统计代码。</footer>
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
    return isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { hour12: false });
  }
  function selectedFiles() {
    return Array.from(fileInput.files || []);
  }
  function updateFileLabel() {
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
    const batch = modeSelect.value === 'batch';
    teacherInput.disabled = batch;
    teacherField.classList.toggle('disabled', batch);
    submitBtn.textContent = batch ? '批量加入队列' : '开始生成';
    modeHint.textContent = batch
      ? '批量模式：每个文件作为一份独立提交包，各自推导教师姓名并单独排队；提交后可在此页查看队列。'
      : '单个模式：同一教师的多个文件会合并为一份提交，多文件时必须填写教师姓名。';
    updateFileLabel();
  }
  modeSelect.addEventListener('change', applyMode);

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
    if (queueBusy) return;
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

  let lastTeachersPayload = { teachers: [] };

  function renderHomeCards(payload) {
    const teachers = payload.teachers || [];
    const approvedCount = teachers.filter((t) => t.approved).length;
    const paperCount = teachers.reduce((sum, t) => sum + Number(t.papers || 0), 0);
    const builtCount = teachers.filter((t) => t.has_homepage).length;
    $('home-teacher-count').textContent = teachers.length;
    $('home-approved-count').textContent = approvedCount;
    $('home-paper-count').textContent = paperCount;
    $('home-built-count').textContent = builtCount;
    const query = String(($('home-search').value || '')).trim().toLowerCase();
    const visible = teachers.filter((t) => {
      if (!query) return true;
      const haystack = [
        t.name, t.display_name, t.department, t.affiliation, t.tagline,
        (t.research_areas || []).join(' ')
      ].join(' ').toLowerCase();
      return haystack.indexOf(query) >= 0;
    });
    $('home-hint').textContent = teachers.length
      ? ('共 ' + teachers.length + ' 位导师 · 主页 ' + builtCount + ' 个'
         + (query ? ' · 筛选出 ' + visible.length + ' 位' : ''))
      : '暂无导师数据';
    const grid = $('home-grid');
    if (!teachers.length) {
      grid.innerHTML = '<div class="home-empty">暂无导师数据。上传教师提交包并生成报告后，可在这里生成个人主页。</div>';
      return;
    }
    if (!visible.length) {
      grid.innerHTML = '<div class="home-empty">没有匹配“' + esc(query) + '”的导师。</div>';
      return;
    }
    const renderHomeCard = (t) => {
      const approved = !!t.approved;
      const areas = (t.research_areas || []).slice(0, 3)
        .map((area) => '<span class="home-tag">' + esc(area) + '</span>').join('');
      const tagline = t.tagline || '尚未生成 AI 主页，点击“进入主页”查看规则回退版本。';
      const homeLabel = t.has_homepage ? '进入主页' : '查看主页';
      const status = '<span class="badge ' + (approved ? 'ok' : 'no') + ' home-status">'
        + (approved ? '已通过' : '未通过') + '</span>';
      const reportLink = t.has_report
        ? '<a class="btn ghost small" href="' + esc(withToken(t.report_url)) + '" target="_blank" rel="noopener">官方报告</a>'
        : '';
      const reviewLink = IS_REVIEWER
        ? '<a class="btn ghost small" href="' + esc(withToken(t.review_url)) + '">审核对比</a>'
        : '';
      return '<article class="home-card">'
        + '<div class="home-card-top">'
        + '<span class="home-avatar">' + esc(String(t.name || '?').slice(0, 1)) + '</span>'
        + '<div style="min-width:0"><h3><a href="' + esc(withToken(t.homepage_url)) + '">' + esc(t.display_name || t.name) + '</a></h3>'
        + '<p class="home-aff">' + esc(t.department || t.affiliation || '单位待补充') + '</p></div>'
        + status + '</div>'
        + '<p class="home-tagline">' + esc(tagline) + '</p>'
        + '<div class="home-tags">' + (areas || '<span class="home-tag">研究方向待整理</span>') + '</div>'
        + '<div class="home-card-foot"><span>' + Number(t.papers || 0) + ' 篇论文</span>'
        + '<span>' + (t.has_homepage ? '主页已生成' : '待生成主页') + '</span>'
        + '<div class="actions"><a class="btn small" href="' + esc(withToken(t.homepage_url)) + '">' + homeLabel + '</a>'
        + reportLink + reviewLink + '</div></div>'
        + '</article>';
    };
    const groups = new Map();
    visible.forEach((t) => {
      const department = String(t.department || t.affiliation || '未分类').trim() || '未分类';
      if (!groups.has(department)) groups.set(department, []);
      groups.get(department).push(t);
    });
    const ordered = Array.from(groups.entries()).sort((a, b) => {
      if (b[1].length !== a[1].length) return b[1].length - a[1].length;
      return a[0].localeCompare(b[0], 'zh-Hans-CN');
    });
    grid.innerHTML = ordered.map(([department, items]) => {
      return '<h3 class="home-group-title"><span>' + esc(department) + '</span>'
        + '<span class="hint">' + items.length + ' 位导师</span></h3>'
        + items.map(renderHomeCard).join('');
    }).join('');
  }

  function renderTeachers(payload) {
    const teachers = payload.teachers || [];
    lastTeachersPayload = payload;
    const approvedCount = teachers.filter((t) => t.approved).length;
    $('teacher-hint').textContent = '共 ' + teachers.length
      + ' 位 · 已通过 ' + approvedCount + ' 位';
    renderHomeCards(payload);
    const body = $('teacher-body');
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
        + (IS_REVIEWER ? '审核对比' : '审核 / 生成') + '</a>');
      actions.push('<a class="btn ghost small" href="' + esc(withToken(t.dashboard_url)) + '" target="_blank" rel="noopener">数据看板</a>');
      if (!IS_REVIEWER) {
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
    $('teacher-hint').textContent = '加载中…';
    try {
      renderTeachers(await api('/api/teachers'));
    } catch (err) {
      $('teacher-hint').textContent = '加载失败';
      $('teacher-body').innerHTML = '<tr><td colspan="6" class="empty">' + esc(err.message) + '</td></tr>';
      $('home-hint').textContent = '加载失败';
    }
  }

  $('home-search').addEventListener('input', () => renderHomeCards(lastTeachersPayload));
  $('rebuild-homepages').addEventListener('click', async () => {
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

  $('teacher-body').addEventListener('click', async (event) => {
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
        $('form-hint').textContent = '主页任务已加入队列：' + teacherName;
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

  applyMode();
  loadTeachers();
  if (!IS_REVIEWER) {
    loadQueue();
    loadPendingChanges();
    setInterval(loadQueue, 2500);
    setInterval(loadPendingChanges, 15000);
  }
})();
</script>
<script nonce="__NONCE__">
(function () {
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const bar = document.getElementById('site-bar');
  const syncBar = () => {
    if (bar) bar.classList.toggle('is-scrolled', window.scrollY > 24);
  };
  syncBar();
  window.addEventListener('scroll', syncBar, { passive: true });

  // Split the hero title into staggered characters.
  document.querySelectorAll('.split-title').forEach((el) => {
    if (el.dataset.split === '1') return;
    const text = (el.textContent || '').trim();
    if (!text) return;
    el.textContent = '';
    Array.from(text).forEach((ch, index) => {
      const span = document.createElement('span');
      span.className = 'char';
      span.style.setProperty('--i', String(index));
      span.textContent = ch === ' ' ? ' ' : ch;
      el.appendChild(span);
    });
    el.dataset.split = '1';
  });

  // Quiet reveal for static blocks.
  const targets = Array.from(document.querySelectorAll(
    '.home-panel, .grid > .card, .section-head, .table-wrap, .queue-card, footer'
  ));
  targets.forEach((el, index) => {
    if (el.hasAttribute('data-reveal')) return;
    el.setAttribute('data-reveal', '');
    el.style.transitionDelay = Math.min(index * 28, 240) + 'ms';
  });
  if (!reduce && 'IntersectionObserver' in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          io.unobserve(entry.target);
        }
      });
    }, { rootMargin: '0px 0px -12% 0px', threshold: 0.08 });
    targets.forEach((el) => io.observe(el));
  } else {
    targets.forEach((el) => el.classList.add('is-visible'));
  }

  // Lightweight drifting constellation; no external libraries.
  const canvas = document.getElementById('bg-canvas');
  if (!canvas || !canvas.getContext) return;
  const ctx = canvas.getContext('2d');
  let width = 0;
  let height = 0;
  let points = [];
  let raf = 0;

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    canvas.style.width = width + 'px';
    canvas.style.height = height + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const count = Math.min(72, Math.max(26, Math.floor(width / 24)));
    points = Array.from({ length: count }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      vx: (Math.random() - 0.5) * 0.18,
      vy: (Math.random() - 0.5) * 0.18,
      r: Math.random() * 1.3 + 0.35
    }));
  }

  function draw() {
    ctx.clearRect(0, 0, width, height);
    for (const p of points) {
      if (!reduce) {
        p.x += p.vx;
        p.y += p.vy;
        if (p.x < 0 || p.x > width) p.vx *= -1;
        if (p.y < 0 || p.y > height) p.vy *= -1;
      }
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(243,239,230,.34)';
      ctx.fill();
    }
    for (let i = 0; i < points.length; i += 1) {
      for (let j = i + 1; j < points.length; j += 1) {
        const a = points[i];
        const b = points[j];
        const distance = Math.hypot(a.x - b.x, a.y - b.y);
        if (distance > 124) continue;
        ctx.strokeStyle = 'rgba(243,239,230,' + (0.055 * (1 - distance / 124)).toFixed(3) + ')';
        ctx.lineWidth = 0.5;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }
    }
    if (!reduce) raf = requestAnimationFrame(draw);
  }

  resize();
  draw();
  window.addEventListener('resize', () => {
    cancelAnimationFrame(raf);
    resize();
    draw();
  }, { passive: true });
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
background:radial-gradient(900px 420px at 15% 0,#dbe6ff 0,transparent 60%),
radial-gradient(700px 380px at 90% 100%,#d9f4ef 0,transparent 55%),var(--bg);
color:var(--ink);font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
padding:28px 18px}
.card{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);
border-radius:var(--radius);box-shadow:0 22px 60px rgba(20,32,58,.16);overflow:hidden}
.head{background:linear-gradient(135deg,#0f172a,#172554);color:#fff;padding:26px 28px 22px}
.head .eyebrow{font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#9fb4ef;font-weight:700}
.head h1{margin:8px 0 4px;font-size:24px}
.head p{margin:0;color:#c8d6ff;font-size:13px}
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
.opt{font-weight:400;color:var(--muted)}
.reviewer-login{margin:0 28px 4px;border-top:1px solid var(--line);padding-top:14px}
.reviewer-login summary{cursor:pointer;font-size:13px;font-weight:700;color:var(--ink)}
.reviewer-login form{padding:14px 0 0}
.reviewer-login .hint{padding:10px 0 0}

/* Editorial dark login — original implementation. */
:root{--ink:#f3efe6;--muted:#98938a;--line:rgba(243,239,230,.15);--bg:#050505;
  --serif:"Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans:"Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);
  background-image:radial-gradient(760px 520px at 12% 0%,rgba(255,255,255,.06),transparent 68%),
  radial-gradient(620px 460px at 92% 100%,rgba(201,164,107,.06),transparent 66%)}
.card{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:24px;
  box-shadow:0 40px 90px rgba(0,0,0,.45);backdrop-filter:blur(14px);
  animation:cardIn .9s cubic-bezier(.19,1,.22,1) both}
.head{background:none;border-bottom:1px solid var(--line);padding:34px 32px 26px;color:var(--ink)}
.head .eyebrow{color:var(--muted);font-size:9.5px;letter-spacing:.26em;font-weight:500}
.head h1{font-family:var(--serif);font-weight:400;font-size:34px;letter-spacing:-.03em;margin:14px 0 6px}
.head p{color:var(--muted);font-size:11.5px;letter-spacing:.06em}
form{padding:26px 32px 10px}
label{color:var(--muted);font-size:9.5px;letter-spacing:.16em;text-transform:uppercase;font-weight:500}
input{background:rgba(255,255,255,.03);border:1px solid var(--line);border-radius:10px;
  color:var(--ink);padding:13px 14px}
input:focus{outline:1px solid var(--ink);border-color:var(--ink)}
.btn{background:rgba(243,239,230,.08);color:var(--ink);border:1px solid var(--line);
  border-radius:999px;font-weight:600;letter-spacing:.05em;
  padding:13px 18px;transition:transform .3s,background .3s,border-color .3s}
.btn:hover{background:rgba(243,239,230,.16);border-color:rgba(243,239,230,.34);
  filter:none;transform:translateY(-1px)}
.error{background:rgba(217,133,133,.12);color:#e3a3a3;border:1px solid rgba(217,133,133,.28)}
.hint{color:var(--muted);font-size:10.5px;line-height:1.8}
.hint code{background:rgba(255,255,255,.06);color:var(--ink)}
.foot{border-top:1px solid var(--line);color:var(--muted);font-size:10px;letter-spacing:.06em}
.reviewer-login{border-top-color:var(--line)}
.reviewer-login summary{color:var(--ink);font-weight:500;letter-spacing:.04em}
@keyframes cardIn{from{opacity:0;transform:translateY(26px)}to{opacity:1;transform:none}}
@media(prefers-reduced-motion:reduce){.card{animation:none}}

"""

_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="same-origin">
<title>登录 · Check-Mentor</title>
<style>__CSS__</style>
</head>
<body>
<main class="card">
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
  <div class="foot">连续失败会触发账号锁定与 IP 限速；所有登录事件均记录审计日志。</div>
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
            "并提交审核意见或修改建议；修改建议需管理员审核后才会写入报告。"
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
header{background:linear-gradient(135deg,#0f172a,#172554);color:#fff;padding:22px clamp(18px,6vw,64px)}
header a{color:#c8d6ff;text-decoration:none;margin-right:16px;font-size:13px}
header h1{margin:8px 0 0;font-size:clamp(22px,3vw,32px)}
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

/* Editorial reading theme — original implementation. */
:root{--ink:#f3efe6;--muted:#98938a;--line:rgba(243,239,230,.15);--bg:#050505;
  --serif:"Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans:"Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
html{scroll-behavior:smooth}
::selection{background:#f3efe6;color:#050505}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);line-height:1.95;font-size:15.5px;
  -webkit-font-smoothing:antialiased}
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:-1;
  background:radial-gradient(800px 520px at 14% 0%,rgba(255,255,255,.06),transparent 68%),
  radial-gradient(660px 420px at 92% 20%,rgba(201,164,107,.05),transparent 66%)}
.read-progress{position:fixed;left:0;top:0;width:100%;height:2px;background:var(--ink);z-index:100;
  transform-origin:left;transform:scaleX(0);animation:readProgress linear both;
  animation-timeline:scroll(root block)}
@keyframes readProgress{from{transform:scaleX(0)}to{transform:scaleX(1)}}
header{position:relative;max-width:980px;margin:0 auto;background:none;color:var(--ink);
  padding:96px clamp(20px,5vw,56px) 28px}
header a{color:var(--muted);font-size:10px;letter-spacing:.16em;text-transform:uppercase;
  margin-right:22px;transition:color .3s}
header a:hover{color:var(--ink);text-decoration:none}
header h1{font-family:var(--serif);font-weight:400;font-size:clamp(40px,6vw,78px);line-height:.98;
  letter-spacing:-.035em;margin:32px 0 10px}
.report-teacher{color:var(--muted);font-size:12px;letter-spacing:.2em;text-transform:uppercase;margin:0}
main{max-width:860px;margin:26px auto 90px;background:rgba(255,255,255,.022);
  border:1px solid var(--line);border-radius:24px;padding:clamp(26px,5vw,64px);
  box-shadow:0 40px 90px rgba(0,0,0,.36);backdrop-filter:blur(8px)}
.report-body{font-size:15.5px;color:#d8d4cb}
.report-body h1{font-family:var(--serif);font-weight:400;font-size:clamp(30px,4vw,46px);line-height:1.2;
  letter-spacing:-.025em;border-bottom:1px solid var(--line);padding-bottom:18px;margin:0 0 30px}
.report-body h2{font-family:var(--serif);font-weight:400;font-size:clamp(24px,3vw,34px);
  letter-spacing:-.02em;margin-top:52px;line-height:1.25}
.report-body h3{font-family:var(--serif);font-weight:400;font-size:21px;margin-top:34px;color:var(--ink)}
.report-body p{margin:0 0 1.35em}
.report-body > p:first-of-type::first-letter{font-family:var(--serif);float:left;font-size:4.1em;
  line-height:.78;padding:8px 12px 0 0;color:var(--warm)}
.report-body a{color:var(--ink);border-bottom:1px solid rgba(243,239,230,.35)}
.report-body a:hover{text-decoration:none;border-bottom-color:var(--ink)}
.report-body sup.footnote-ref a{color:var(--warm);border:0;font-weight:500}
.report-body .footnote{margin-top:52px;border-top:1px solid var(--line);padding-top:18px;
  font-size:11.5px;color:var(--muted)}
.report-body .footnote ol{padding-left:20px}
.report-body .footnote li{margin:9px 0;line-height:1.7}
.report-body a.footnote-backref{border:0;margin-left:4px;color:var(--muted)}
.report-body table{border-collapse:collapse;width:100%;margin:22px 0;font-size:12.5px}
.report-body th,.report-body td{border:1px solid var(--line);padding:10px 12px;text-align:left}
.report-body th{background:rgba(255,255,255,.04);font-weight:500;letter-spacing:.08em}
.report-body code{background:rgba(255,255,255,.06);padding:2px 6px;border-radius:4px;font-size:.9em}
.report-body pre{background:rgba(255,255,255,.045);padding:18px;border-radius:12px;overflow:auto;
  border:1px solid var(--line)}
.report-body blockquote{margin:22px 0;padding:16px 22px;border-left:2px solid var(--warm);
  background:rgba(201,164,107,.06);color:#d8d4cb;border-radius:0 12px 12px 0}
.report-body img{max-width:100%;border-radius:12px}
.report-body ul,.report-body ol{padding-left:24px}
.report-body li{margin:6px 0}
@supports(animation-timeline:view()){
  .report-body h2{animation:headingRise both;animation-timeline:view();animation-range:entry 0% cover 18%}
}
@keyframes headingRise{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
@media(max-width:640px){
  header{padding-top:70px}
  main{border-radius:18px;margin:16px 12px 60px}
  .report-body{font-size:14.5px}
}
@media print{
  body{background:#fff;color:#111}
  body::before,.read-progress{display:none}
  header{display:none}
  main{background:#fff;border:0;box-shadow:none;margin:0;padding:0;max-width:none}
  .report-body h1,.report-body h2,.report-body h3{color:#111}
}

"""


def _report_page(teacher: str, text: str) -> str:
    # 报告可能包含教师提交的原文，先转义尖括号，禁止注入原始 HTML
    safe_text = text.replace("<", "&lt;").replace(">", "&gt;")
    try:
        import markdown as markdown_lib

        body = markdown_lib.markdown(
            safe_text,
            extensions=["tables", "fenced_code", "sane_lists", "footnotes"],
        )
    except Exception:
        body = f"<pre>{html.escape(safe_text)}</pre>"
    teacher_url = quote(teacher)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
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
header.top{background:radial-gradient(1000px 340px at 12% -20%,#3056d3 0,transparent 60%),
linear-gradient(135deg,#0f172a 0,#172554 100%);color:#fff;padding:24px clamp(18px,5vw,56px) 28px}
header.top .nav{display:flex;gap:16px;flex-wrap:wrap;align-items:center;font-size:13px}
header.top .nav a{color:#c8d6ff}
header.top h1{margin:12px 0 4px;font-size:clamp(24px,3.4vw,36px)}
header.top p{margin:0;color:#c8d6ff;font-size:13.5px}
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
.pane{padding:0;overflow:hidden;display:flex;flex-direction:column;max-height:calc(100vh - 130px)}
.pane-head{display:flex;justify-content:space-between;align-items:center;gap:10px;
padding:15px 18px;border-bottom:1px solid var(--line);background:#fbfcff;position:sticky;top:0;z-index:2}
.pane-head h2{margin:0;font-size:17px}
.pane-body{padding:16px 18px 24px;overflow:auto}
.meta-line{font-size:12px;color:var(--muted);margin-bottom:12px;word-break:break-word}
.block{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:12px;background:#fff}
.block>summary{cursor:pointer;font-weight:800;font-size:13.5px;color:var(--ink)}
.block .prose{margin-top:8px;font-size:13px;white-space:pre-wrap;word-break:break-word}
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
/* Editorial dark workspace theme — original implementation. */
html{scrollbar-color:rgba(243,239,230,.3) #050505}
::selection{background:#f3efe6;color:#050505}
:root{--ink:#f3efe6;--muted:#98938a;--line:rgba(243,239,230,.15);--bg:#050505;
  --card:#0b0b0c;--accent:#f3efe6;--green:#9fc4b5;--warm:#c9a46b;--danger:#d98585;
  --radius:18px;--shadow:0 30px 70px rgba(0,0,0,.35);
  --serif:"Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans:"Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:14px}
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:-1;
  background:radial-gradient(820px 520px at 10% 0%,rgba(255,255,255,.055),transparent 68%),
  radial-gradient(620px 440px at 92% 20%,rgba(201,164,107,.05),transparent 66%)}
a{color:var(--ink)}
header.top{background:none;border-bottom:1px solid var(--line);color:var(--ink);
  padding:34px clamp(18px,5vw,56px) 30px}
header.top .nav a{color:var(--muted);font-size:10px;letter-spacing:.14em;text-transform:uppercase}
header.top .nav a:hover{color:var(--ink);text-decoration:none}
header.top h1{font-family:var(--serif);font-weight:400;font-size:clamp(32px,4.6vw,58px);
  letter-spacing:-.03em;line-height:1}
header.top p{color:var(--muted);font-size:12px}
main{max-width:1600px}
.card,.kpi,.block,.pub,.pane,.table-wrap{background:rgba(255,255,255,.025)!important;
  border:1px solid var(--line)!important;box-shadow:0 24px 60px rgba(0,0,0,.28)!important;
  backdrop-filter:blur(8px)}
.kpi .value{font-family:var(--serif);font-weight:400;color:var(--ink)}
.kpi .label,.meta-line,.pub-meta,.terms,.status,.caveat{color:var(--muted)}
.action h2,.pane-head h2,.block>summary,.pub-head h3{font-family:var(--serif);font-weight:400;color:var(--ink)}
.pane-head{background:rgba(255,255,255,.03)!important;border-bottom-color:var(--line)!important}
.pane-body{background:transparent}
.block>summary{color:var(--ink)}
.block .prose,.req-text,.note,.report-body{color:#d7d3ca}
.note{background:rgba(255,255,255,.04)!important;color:#d7d3ca!important}
.req{border-bottom-color:var(--line)}
.track{background:rgba(255,255,255,.07)}
.block,.pub{border-color:var(--line)!important}
.pub.miss{background:rgba(217,133,133,.06)!important;border-color:rgba(217,133,133,.24)!important}
.pub.supplement{background:rgba(201,164,107,.06)!important;border-color:rgba(201,164,107,.24)!important}
.supplement-block{border-color:rgba(201,164,107,.24)!important}
.supplement-note{background:rgba(201,164,107,.08)!important;color:#d8b77e!important}
.extra,.change,.upload-group,.raw-report-text,
.comment-form input[type=text],.comment-form textarea{
  background:rgba(255,255,255,.025)!important;border-color:var(--line)!important;color:var(--ink)!important}
.comment-form input::placeholder,.comment-form textarea::placeholder{color:var(--muted)}
.comment-form input:focus,.comment-form textarea:focus,.raw-report-text:focus{
  outline:1px solid var(--ink);border-color:var(--ink)}
.change-block.old{background:rgba(217,133,133,.08)!important;border-color:rgba(217,133,133,.24)!important;color:#e3c3c3}
.change-block.new{background:rgba(159,196,181,.08)!important;border-color:rgba(159,196,181,.24)!important;color:#c4ddd2}
.report-body blockquote{background:rgba(201,164,107,.06);border-left-color:var(--warm);color:#d7d3ca}
.report-body code{background:rgba(255,255,255,.06);color:var(--ink)}
.report-body pre{background:rgba(255,255,255,.045);border:1px solid var(--line);color:#d7d3ca}
.report-body th{background:rgba(255,255,255,.04)}
.check input{accent-color:var(--ink)}
.btn{background:rgba(243,239,230,.08);color:var(--ink);border:1px solid var(--line);
  border-radius:999px;font-weight:600;letter-spacing:.04em}
.btn:hover{background:rgba(243,239,230,.16);border-color:rgba(243,239,230,.34);filter:none}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
.btn.ghost:hover{background:rgba(255,255,255,.06);border-color:rgba(243,239,230,.34)}
.badge.ok{background:rgba(159,196,181,.12);color:#b9d6cb}
.badge.miss{background:rgba(217,133,133,.12);color:#e3a3a3}
.badge.info{background:rgba(243,239,230,.08);color:var(--ink)}
.badge.warm{background:rgba(201,164,107,.12);color:#d8b77e}
select{background:rgba(255,255,255,.03);border:1px solid var(--line);color:var(--ink)}
select option{background:#0b0b0c}
.alert.warn{background:rgba(201,164,107,.08);border-color:rgba(201,164,107,.22);color:#d8b77e}
.alert.info{background:rgba(243,239,230,.05);border-color:var(--line);color:#d7d3ca}
.track .fill{background:var(--green)}
.fill.low{background:var(--danger)}.fill.mid{background:var(--warm)}
.upload-group summary{color:var(--ink)}
.notice-inline{background:rgba(201,164,107,.08);color:#d8b77e;border:1px solid rgba(201,164,107,.22)}
.file-list,.caveat{color:var(--muted)}
table{font-size:12px}
th{color:var(--muted);font-size:9.5px;letter-spacing:.16em;text-transform:uppercase}
td{border-bottom-color:rgba(243,239,230,.08)}

"""

_REVIEW_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="__CSRF__">
<title>__PAGE_TITLE__</title>
<style>__CSS__</style>
</head>
<body data-teacher="__TEACHER_ATTR__" data-auth-mode="__AUTH_MODE__" data-reviewer="__IS_REVIEWER__">
<header class="top">
  <div class="nav">
    <a href="/">← 返回首页</a>
    <a href="__HOMEPAGE_URL__">个人主页（非官方）</a>
    <a href="__DASHBOARD_URL__">数据看板</a>
    <a href="__REPORT_URL__">查看官方报告</a>
    <a href="__DOWNLOAD_URL__">下载 Markdown</a>
  </div>
  <h1>提交内容 × 生成报告</h1>
  <p>__REVIEW_HINT__</p>
</header>
<main>
  <section class="action card">
    <div>
      <h2>一键重新生成报告</h2>
      <p>复用 data/__TEACHER_TEXT__ 中已入库的论文与教师要求重新运行分析，无需重新上传；原始提交快照不会被修改。</p>
    </div>
    <div class="controls">
      <label>语言
        <select id="language"><option value="Chinese" selected>中文</option><option value="English">English</option></select>
      </label>
      <label class="check"><input id="test-mode" type="checkbox"> 快速模式</label>
      <button class="btn" type="button" id="regen-btn" __REGEN_DISABLED__>一键生成报告</button>
      <span class="status" id="regen-status">__REGEN_HINT__</span>
    </div>
  </section>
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

  btn.addEventListener('click', async () => {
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
    text = str(value or "").strip()
    if not text:
        return "—"
    return text.replace("T", " ")[:16]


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
    # summary.md 兜底时自述与教师要求可能是同一段文字，避免重复展示
    if profile_text == str(submission.get("requirements") or "").strip():
        profile_text = ""
    profile_html = ""
    if profile_text:
        profile_html = (
            '<details class="block" open><summary>课题组 / 个人自述</summary>'
            f'<div class="prose">{_nl2br(profile_text)}</div></details>'
        )
    requirements = checks.get("requirements") or []
    requirements_html = (
        '<div class="block"><details open><summary>教师要求与方向（'
        f"{len(requirements)} 条）</summary>"
        + "".join(_review_requirement(item) for item in requirements)
        + "</details></div>"
        if requirements
        else '<div class="block"><b>教师要求</b><div class="prose">未提交教师要求。</div></div>'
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
        '<div class="review-grid">'
        '<section class="card pane"><div class="pane-head">'
        f'<h2>教师提交内容</h2>{origin_badge}</div>'
        f'<div class="pane-body"><div class="meta-line">{_esc(submission_meta)}</div>'
        f'{profile_html}{requirements_html}{publications_html}{supplements_html}{files_html}{snapshot_notes}'
        '<p class="caveat">覆盖比例按 DOI、标题与关键词自动估计，仅用于人工复核提示。</p>'
        "</div></section>"
        '<section class="card pane"><div class="pane-head"><h2>生成报告</h2>'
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
    comments: list[dict[str, Any]] | None = None,
    changes: list[dict[str, Any]] | None = None,
    files_data: dict[str, Any] | None = None,
    author_default: str = "审核员",
) -> str:
    teacher = str(data.get("teacher") or "")
    teacher_url = quote(teacher)
    can_regenerate = bool(data.get("can_regenerate")) and not is_reviewer
    title = f"{teacher} · 提交与报告对比"
    review_hint = (
        "请核对教师提交内容与报告覆盖情况，提交审核意见与修改建议；"
        "修改建议需管理员审核通过后才会写入报告。"
        if is_reviewer
        else "逐条核对教师提交的要求、论文与说明是否进入报告；"
        "可直接使用已入库数据一键重新生成，并在页面底部审核修改建议。"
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
        (
            "__REGEN_DISABLED__",
            "" if can_regenerate else 'disabled title="缺少 data/ 分析目录"',
        ),
        (
            "__REGEN_HINT__",
            "复用已入库数据重新生成"
            if can_regenerate
            else "缺少 data/ 分析目录，无法重新生成",
        ),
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
        + _review_changes_html(
            teacher,
            changes,
            is_admin=is_admin,
            is_reviewer=is_reviewer,
            author_default=author_default,
            report_text=str((data.get("report") or {}).get("text") or ""),
        )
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
        teacher_status=TeacherStatusStore(
            runtime / "reviews" / "teacher_status.db"
        ),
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
        if _is_reviewer(getattr(request.state, "user", None)) and not _reviewer_allowed(
            request.method, request.url.path
        ):
            return _apply_security_headers(
                _reviewer_forbidden(request), request, nonce
            )
        response = await call_next(request)
        return _apply_security_headers(response, request, nonce)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        session = getattr(request.state, "session", None)
        user = getattr(request.state, "user", None)
        is_reviewer = _is_reviewer(user)
        csrf = session.csrf_token if session else ""
        hero_text = (
            "浏览导师个人主页、官方报告与提交对比，并在对比页提交审核意见。"
            if is_reviewer
            else "从导师主页开始浏览非官方 AI 介绍与公开信息；上传教师论文 PDF、"
            "ZIP 提交包或 Markdown 可自动完成原文解析、分析、成文，并单独生成官方报告。"
        )
        body = (
            _INDEX_HTML.replace("__CSS__", _INDEX_CSS)
            .replace("__CSRF__", html.escape(csrf, quote=True))
            .replace("__AUTH_MODE__", settings.auth_mode)
            .replace("__IS_REVIEWER__", "1" if is_reviewer else "0")
            .replace(
                "__IS_ADMIN__",
                "1" if _is_admin(request, settings) else "0",
            )
            .replace("__HERO_TEXT__", html.escape(hero_text))
            .replace("__ACCOUNT_BLOCK__", _account_block(request, settings))
            .replace("__NONCE__", html.escape(request.state.csp_nonce, quote=True))
        )
        return HTMLResponse(body)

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
        return Response(status_code=204)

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
        can_view_files = is_reviewer or is_admin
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

    return app
