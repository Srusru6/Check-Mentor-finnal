"""可部署的 Web 服务：上传教师提交包，异步生成报告与 Dashboard。

启动方式::

    uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1

设计要点：

- 报告生成是长任务，放入单线程 ``ThreadPoolExecutor`` 排队执行；
- 任务状态持久化到 ``<workspace>/runtime/jobs/*.json``，重启后仍可查询；
- ``CHECK_MENTOR_API_TOKEN`` 设置后，上传、任务、审核与一键生成需要 Token；
- 审核页把教师原始提交快照与报告并排展示，并支持复用已入库数据重新生成；
- Dashboard / 报告是只读产物，默认公开，便于分享；如需整体私有化，
  请在反向代理层加认证；
- 所有上传文件都会做文件名清洗和总大小限制，防止路径穿越与磁盘占满。
"""
from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from .auto_report import regenerate_report, run_pdf_report
from .dashboard import build_dashboard
from .review import SNAPSHOT_FILENAME, build_review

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

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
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
        return jobs[:limit]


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
    keep_uploads: bool


def _settings(request: Request) -> Settings:
    return request.app.state.settings


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------


def require_token(request: Request) -> None:
    """可选 Bearer Token：未配置 ``CHECK_MENTOR_API_TOKEN`` 时不做限制。"""
    expected = os.getenv("CHECK_MENTOR_API_TOKEN", "").strip()
    if not expected:
        return
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
    supplied = supplied or request.headers.get("x-api-token", "").strip()
    supplied = supplied or request.query_params.get("token", "").strip()
    if not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=401,
            detail="需要有效的 API Token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ---------------------------------------------------------------------------
# 教师与产物
# ---------------------------------------------------------------------------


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

    teachers: list[dict[str, Any]] = []
    for name in names:
        if _BAD_TEACHER_CHARS.search(name) or ".." in name:
            continue
        report = output_dir / f"{name}{REPORT_SUFFIX}"
        dashboard = output_dir / f"{name}{DASHBOARD_SUFFIX}"
        data_root = data_dir / name
        stamps = [
            path.stat().st_mtime
            for path in (
                report,
                dashboard,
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
        teachers.append(
            {
                "name": name,
                "papers": _paper_count(root, name),
                "has_report": report.is_file(),
                "has_dashboard": dashboard.is_file(),
                "has_snapshot": (data_root / SNAPSHOT_FILENAME).is_file(),
                "updated_at": updated,
                "dashboard_url": f"/dashboard/{quote(name)}",
                "report_url": f"/report/{quote(name)}",
                "download_url": f"/report/{quote(name)}/download",
                "review_url": f"/review/{quote(name)}",
            }
        )
    teachers.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return teachers


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    teacher = job.get("teacher") or ""
    public = {
        "id": job.get("id"),
        "kind": job.get("kind", "analyze"),
        "status": job.get("status"),
        "teacher": teacher,
        "filename": job.get("filename"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
    }
    if job.get("status") == "success" and teacher:
        public["counts"] = job.get("counts")
        public["report_url"] = f"/report/{quote(teacher)}"
        public["dashboard_url"] = f"/dashboard/{quote(teacher)}"
        public["download_url"] = f"/report/{quote(teacher)}/download"
        public["review_url"] = f"/review/{quote(teacher)}"
    return public


# ---------------------------------------------------------------------------
# 后台任务
# ---------------------------------------------------------------------------


def _cleanup_upload(settings: Settings, job_dir: Path | None) -> None:
    if settings.keep_uploads or job_dir is None:
        return
    shutil.rmtree(job_dir, ignore_errors=True)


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
) -> None:
    settings.jobs.update(job_id, status="running", started_at=_now())
    try:
        if kind == "regenerate":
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


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

_INDEX_CSS = """
:root{--ink:#14203a;--muted:#64708a;--line:#e4e9f2;--bg:#f4f6fb;--card:#fff;
--accent:#3056d3;--green:#0e9f8a;--warm:#e08b2d;--danger:#c93c4b;
--radius:18px;--shadow:0 10px 30px rgba(20,32,58,.07)}
*{box-sizing:border-box}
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
footer{max-width:1180px;margin:0 auto;padding:0 34px 46px;color:var(--muted);font-size:12.5px}
@media(max-width:860px){.grid{grid-template-columns:1fr}}
"""

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Check-Mentor · 学术画像报告服务</title>
<style>__CSS__</style>
</head>
<body>
<header class="hero">
  <div class="eyebrow">CHECK-MENTOR · WEB SERVICE</div>
  <h1>学术画像报告服务</h1>
  <p>上传教师论文 PDF、ZIP 提交包或 Markdown，自动完成原文解析、分析、成文，
     并生成可直接分享的可视化 Dashboard。</p>
  <div class="status"><span class="dot"></span>服务运行中</div>
</header>
<main>
  <div class="grid">
    <section class="card">
      <h2>生成新报告</h2>
      <div class="sub">支持 PDF、ZIP 提交包、Markdown / 文本；多文件上传请填写教师姓名。</div>
      <form id="upload-form">
        <div class="drop" id="drop">
          <b>点击选择文件，或拖拽到此处</b>
          <span id="file-label">PDF / ZIP / MD / TXT / JSON / DOCX</span>
          <input id="files" type="file" name="files" multiple hidden
                 accept=".pdf,.zip,.md,.markdown,.txt,.json,.docx">
        </div>
        <div class="row">
          <div class="field">
            <label for="teacher">教师姓名（可选，默认从提交包推导）</label>
            <input id="teacher" type="text" name="teacher" maxlength="80" placeholder="例如：张三">
          </div>
          <div class="field">
            <label for="language">报告语言</label>
            <select id="language" name="language">
              <option value="Chinese" selected>中文</option>
              <option value="English">English</option>
            </select>
          </div>
        </div>
        <label class="check"><input type="checkbox" name="test_mode"> 快速模式（仅处理少量论文，用于验证）</label>
        <div class="form-actions">
          <button class="btn" type="submit" id="submit-btn">开始生成</button>
          <span class="muted" id="form-hint"></span>
        </div>
      </form>
      <section class="job" id="job" hidden>
        <div class="job-head"><h3 id="job-title">任务</h3><span class="pill" id="job-pill">排队中</span></div>
        <p id="job-detail"></p>
        <div class="links" id="job-links"></div>
      </section>
      <details class="token">
        <summary>API Token（服务端启用鉴权时填写）</summary>
        <div class="row">
          <input id="token" type="text" autocomplete="off" placeholder="Bearer Token">
          <button class="btn ghost small" type="button" id="save-token">保存</button>
        </div>
        <div class="notice">Token 只保存在当前浏览器。未设置服务端 Token 时可留空。</div>
      </details>
    </section>

    <section class="card">
      <h2>服务能力</h2>
      <div class="sub">从原始论文到公开报告，全流程自动完成。</div>
      <div class="job" style="margin-top:0">
        <h3>1 · 原文优先</h3>
        <p>PDF 自动转 Markdown；只有 DOI / arXiv 时自动获取开放全文，再基于原文分析。</p>
      </div>
      <div class="job">
        <h3>2 · 教师要求最高优先级</h3>
        <p>提交包中的研究方向、招生期望会注入全部分析提示词，论文信息作为事实依据。</p>
      </div>
      <div class="job">
        <h3>3 · 报告 + Dashboard</h3>
        <p>生成正式报告、自包含可视化页面与运行记录，产物可直接下载或分享。</p>
      </div>
    </section>
  </div>

  <div class="section-head">
    <h2>已有教师画像</h2>
    <span class="hint" id="teacher-hint">加载中…</span>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>教师</th><th>论文</th><th>更新时间</th><th>产物</th><th>操作</th></tr></thead>
      <tbody id="teacher-body"><tr><td colspan="5" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>
</main>
<footer>Check-Mentor · 本页面不加载外部字体、脚本或统计代码。</footer>
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const form = $('upload-form');
  const fileInput = $('files');
  const drop = $('drop');
  const fileLabel = $('file-label');
  const tokenInput = $('token');
  const jobPanel = $('job');
  const submitBtn = $('submit-btn');

  tokenInput.value = localStorage.getItem('cm_token') || '';

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }
  function authHeaders() {
    const token = tokenInput.value.trim();
    return token ? { 'Authorization': 'Bearer ' + token } : {};
  }
  function withToken(url) {
    const token = tokenInput.value.trim();
    if (!token) return url;
    return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(token);
  }
  async function api(path, options) {
    const opts = Object.assign({}, options || {});
    opts.headers = Object.assign({}, opts.headers || {}, authHeaders());
    const res = await fetch(path, opts);
    if (res.status === 401) {
      throw new Error('需要有效的 API Token，请在页面底部填写后重试');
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
    if (!files.length) {
      fileLabel.textContent = 'PDF / ZIP / MD / TXT / JSON / DOCX';
      return;
    }
    const total = files.reduce((sum, f) => sum + f.size, 0);
    fileLabel.textContent = files.map((f) => f.name).join('、') + '（' + (total / 1048576).toFixed(1) + ' MB）';
  }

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

  $('save-token').addEventListener('click', () => {
    localStorage.setItem('cm_token', tokenInput.value.trim());
    $('form-hint').textContent = 'Token 已保存';
    loadTeachers();
  });

  function setPill(status) {
    const labels = { queued: '排队中', running: '生成中', success: '已完成', failed: '失败' };
    const pill = $('job-pill');
    pill.className = 'pill ' + status;
    pill.textContent = labels[status] || status;
  }
  function renderJob(job) {
    jobPanel.hidden = false;
    $('job-title').textContent = job.teacher ? ('任务 · ' + job.teacher) : ('任务 · ' + (job.id || ''));
    setPill(job.status);
    const lines = [];
    lines.push('文件：' + (job.filename || '—'));
    lines.push('创建：' + formatTime(job.created_at));
    if (job.status === 'success') {
      const counts = job.counts || {};
      lines.push('论文统计：main ' + (counts.main || 0) + ' / ref1 ' + (counts.ref1 || 0) + ' / cited ' + (counts.cited || 0));
    }
    if (job.error) lines.push('错误：' + job.error);
    $('job-detail').textContent = lines.join(' · ');
    const links = [];
    if (job.status === 'success') {
      if (job.review_url) links.push('<a class="btn small" href="' + esc(withToken(job.review_url)) + '">审核对比</a>');
      if (job.dashboard_url) links.push('<a class="btn ghost small" href="' + esc(job.dashboard_url) + '" target="_blank" rel="noopener">打开 Dashboard</a>');
      if (job.report_url) links.push('<a class="btn ghost small" href="' + esc(job.report_url) + '" target="_blank" rel="noopener">查看报告</a>');
      if (job.download_url) links.push('<a class="btn ghost small" href="' + esc(job.download_url) + '">下载 Markdown</a>');
    }
    $('job-links').innerHTML = links.join('');
  }
  function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

  async function pollJob(id) {
    for (let attempt = 0; attempt < 900; attempt += 1) {
      await sleep(2000);
      try {
        const job = await api('/api/jobs/' + encodeURIComponent(id));
        renderJob(job);
        if (job.status === 'success' || job.status === 'failed') {
          submitBtn.disabled = false;
          loadTeachers();
          return;
        }
      } catch (err) {
        $('job-detail').textContent = err.message;
        submitBtn.disabled = false;
        return;
      }
    }
    submitBtn.disabled = false;
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!selectedFiles().length) {
      $('form-hint').textContent = '请先选择文件';
      return;
    }
    submitBtn.disabled = true;
    $('form-hint').textContent = '正在上传…';
    jobPanel.hidden = false;
    setPill('queued');
    $('job-title').textContent = '任务已提交';
    $('job-detail').textContent = '等待服务端接收文件…';
    $('job-links').innerHTML = '';
    try {
      const data = await api('/api/analyze', { method: 'POST', body: new FormData(form) });
      $('form-hint').textContent = '已提交，正在排队';
      renderJob(data);
      pollJob(data.id);
      form.reset();
      updateFileLabel();
    } catch (err) {
      $('form-hint').textContent = '';
      $('job-detail').textContent = err.message;
      setPill('failed');
      submitBtn.disabled = false;
    }
  });

  function renderTeachers(payload) {
    const teachers = payload.teachers || [];
    $('teacher-hint').textContent = '共 ' + teachers.length + ' 位';
    const body = $('teacher-body');
    if (!teachers.length) {
      body.innerHTML = '<tr><td colspan="5" class="empty">暂无数据。上传教师提交包后，这里会出现画像。</td></tr>';
      return;
    }
    body.innerHTML = teachers.map((t) => {
      const badges = [
        t.has_report ? '<span class="badge ok">报告</span>' : '<span class="badge no">无报告</span>',
        t.has_dashboard ? '<span class="badge ok">Dashboard</span>' : '',
        t.has_snapshot ? '<span class="badge ok">提交快照</span>' : ''
      ].join('');
      const actions = [];
      actions.push('<a class="btn small" href="' + esc(withToken(t.review_url)) + '">审核 / 生成</a>');
      actions.push('<a class="btn ghost small" href="' + esc(t.dashboard_url) + '" target="_blank" rel="noopener">Dashboard</a>');
      if (t.has_report) {
        actions.push('<a class="btn ghost small" href="' + esc(t.report_url) + '" target="_blank" rel="noopener">报告</a>');
        actions.push('<a class="btn ghost small" href="' + esc(t.download_url) + '">下载</a>');
      }
      return '<tr>'
        + '<td><div class="teacher">' + esc(t.name) + '</div></td>'
        + '<td>' + Number(t.papers || 0) + ' 篇</td>'
        + '<td class="muted">' + esc(formatTime(t.updated_at)) + '</td>'
        + '<td>' + badges + '</td>'
        + '<td><div class="actions">' + actions.join('') + '</div></td>'
        + '</tr>';
    }).join('');
  }

  async function loadTeachers() {
    $('teacher-hint').textContent = '加载中…';
    try {
      renderTeachers(await api('/api/teachers'));
    } catch (err) {
      $('teacher-hint').textContent = '加载失败';
      $('teacher-body').innerHTML = '<tr><td colspan="5" class="empty">' + esc(err.message) + '</td></tr>';
    }
  }

  loadTeachers();
})();
</script>
</body>
</html>
"""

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
.report-body table{border-collapse:collapse;width:100%;margin:14px 0;font-size:13.5px}
.report-body th,.report-body td{border:1px solid #e4e9f2;padding:8px 10px;text-align:left}
.report-body code{background:#f1f4fa;padding:1px 5px;border-radius:4px}
.report-body pre{background:#f6f8fc;padding:14px;border-radius:10px;overflow:auto}
.report-body blockquote{margin:14px 0;padding:10px 16px;border-left:4px solid #3056d3;background:#f7f9ff}
.report-body img{max-width:100%}
@media print{header{display:none}main{border:0;box-shadow:none;margin:0;padding:0}}
"""


def _report_page(teacher: str, text: str) -> str:
    # 报告可能包含教师提交的原文，先转义尖括号，禁止注入原始 HTML
    safe_text = text.replace("<", "&lt;").replace(">", "&gt;")
    try:
        import markdown as markdown_lib

        body = markdown_lib.markdown(
            safe_text, extensions=["tables", "fenced_code", "sane_lists"]
        )
    except Exception:
        body = f"<pre>{html.escape(safe_text)}</pre>"
    teacher_html = html.escape(teacher)
    teacher_url = quote(teacher)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{teacher_html} · 学术画像报告</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<header>
  <a href="/">← 返回首页</a>
  <a href="/dashboard/{teacher_url}">可视化 Dashboard</a>
  <a href="/report/{teacher_url}/download">下载 Markdown</a>
  <h1>{teacher_html} · 学术画像报告</h1>
</header>
<main class="report-body">{body}</main>
</body>
</html>"""


_REVIEW_CSS = """
:root{--ink:#14203a;--muted:#64708a;--line:#e4e9f2;--bg:#f4f6fb;--card:#fff;
--accent:#3056d3;--green:#0e9f8a;--warm:#d98324;--danger:#c93c4b;
--radius:16px;--shadow:0 10px 30px rgba(20,32,58,.07)}
*{box-sizing:border-box}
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
<title>__PAGE_TITLE__</title>
<style>__CSS__</style>
</head>
<body data-teacher="__TEACHER_ATTR__">
<header class="top">
  <div class="nav">
    <a href="/">← 返回首页</a>
    <a href="__DASHBOARD_URL__">可视化 Dashboard</a>
    <a href="__REPORT_URL__">查看报告</a>
    <a href="__DOWNLOAD_URL__">下载 Markdown</a>
  </div>
  <h1>提交内容 × 生成报告</h1>
  <p>逐条核对教师提交的要求、论文与说明是否进入报告；可直接使用已入库数据一键重新生成。</p>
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
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const teacher = document.body.dataset.teacher || '';
  const btn = $('regen-btn');
  const status = $('regen-status');
  const params = new URLSearchParams(location.search);
  const queryToken = params.get('token');
  if (queryToken) localStorage.setItem('cm_token', queryToken);
  const token = queryToken || localStorage.getItem('cm_token') || '';
  const headers = token ? { 'Authorization': 'Bearer ' + token } : {};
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
    matched = "、".join((item.get("matched_terms") or [])[:5])
    return (
        '<div class="req"><div class="req-head"><div class="req-text">'
        f'{_esc(item.get("text"))}</div>{badge}'
        f'<span class="req-score">{_pct(ratio)}</span></div>'
        f'<div class="track"><span class="fill {level}" style="width:{max(2, round(ratio * 100))}%"></span></div>'
        f'<div class="terms">命中关键词：{_esc(matched) if matched else "无"}</div></div>'
    )


def _review_publication(pub: dict[str, Any]) -> str:
    covered = bool(pub.get("covered"))
    badge = (
        f'<span class="badge ok">已覆盖 · {_esc(pub.get("match"))}</span>'
        if covered
        else '<span class="badge miss">可能未覆盖</span>'
    )
    roles = {"main": "代表作", "ref1": "领域参考", "cited": "项目候选"}
    role = roles.get(str(pub.get("role") or "main"), str(pub.get("role") or ""))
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
    coverage = ""
    if not covered:
        coverage = (
            f'<div class="terms">标题关键词覆盖：{_pct(pub.get("coverage"))}'
            + (f'（{"、".join((pub.get("matched_terms") or [])[:5])}）' if pub.get("matched_terms") else "")
            + "</div>"
        )
    return (
        f'<div class="pub{" miss" if not covered else ""}">'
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
        f'{profile_html}{requirements_html}{publications_html}{files_html}{snapshot_notes}'
        '<p class="caveat">覆盖比例按 DOI、标题与关键词自动估计，仅用于人工复核提示。</p>'
        "</div></section>"
        '<section class="card pane"><div class="pane-head"><h2>生成报告</h2>'
        f'<a class="btn ghost small" href="{html.escape(str(report.get("view_url") or "#"), quote=True)}">'
        '在新页面打开</a></div>'
        f'<div class="pane-body" style="padding:0">{report_html}</div>{extras_html}</section>'
        "</div>"
    )


def _review_page(data: dict[str, Any]) -> str:
    teacher = str(data.get("teacher") or "")
    teacher_url = quote(teacher)
    can_regenerate = bool(data.get("can_regenerate"))
    title = f"{teacher} · 提交与报告对比"
    head, tail = _REVIEW_HTML.split("__CONTENT__", 1)
    replacements = [
        ("__CSS__", _REVIEW_CSS),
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
    return head + _review_content(data) + tail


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
    settings = Settings(
        workspace=root,
        uploads=uploads,
        jobs=JobStore(runtime / "jobs"),
        executor=ThreadPoolExecutor(
            max_workers=_env_int("CHECK_MENTOR_JOB_WORKERS", 1),
            thread_name_prefix="cm-job",
        ),
        max_upload_bytes=_env_int("CHECK_MENTOR_MAX_UPLOAD_MB", 200) * 1024 * 1024,
        keep_uploads=_env_bool("CHECK_MENTOR_KEEP_UPLOADS", False),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info("Check-Mentor web service started; workspace=%s", root)
        if not os.getenv("CHECK_MENTOR_API_TOKEN", "").strip():
            logger.warning("CHECK_MENTOR_API_TOKEN is not set; upload API is open")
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

    app = FastAPI(
        title="Check-Mentor 学术画像报告服务",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_INDEX_HTML.replace("__CSS__", _INDEX_CSS))

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "check-mentor", "version": "1.0.0"}

    @app.get("/api/teachers")
    def teachers(request: Request) -> dict[str, Any]:
        data = list_teachers(_settings(request).workspace)
        return {"teachers": data, "count": len(data)}

    @app.post("/api/analyze", dependencies=[Depends(require_token)])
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
        total = 0
        try:
            for index, upload in enumerate(files):
                name = _safe_filename(upload.filename, index)
                dest = job_dir / name
                if dest.exists():
                    dest = job_dir / f"{index}_{name}"
                with open(dest, "wb") as handle:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > cfg.max_upload_bytes:
                            raise HTTPException(
                                status_code=413,
                                detail=f"上传总大小超过限制（{cfg.max_upload_bytes // 1048576} MB）",
                            )
                        handle.write(chunk)
                await upload.close()
                if dest.stat().st_size == 0:
                    dest.unlink(missing_ok=True)
                    continue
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
        return JSONResponse(_public_job(job), status_code=202)

    @app.post(
        "/api/teachers/{teacher}/generate",
        dependencies=[Depends(require_token)],
    )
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
        return JSONResponse(_public_job(job), status_code=202)

    @app.get("/api/jobs", dependencies=[Depends(require_token)])
    def jobs(request: Request, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(100, limit))
        data = [_public_job(job) for job in _settings(request).jobs.list(limit)]
        return {"jobs": data, "count": len(data)}

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
    def job_detail(request: Request, job_id: str) -> dict[str, Any]:
        job = _settings(request).jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return _public_job(job)

    @app.get(
        "/review/{teacher}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_token)],
    )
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
        return HTMLResponse(_review_page(data))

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
        return HTMLResponse(_report_page(teacher, text))

    return app
