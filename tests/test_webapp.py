"""Web 服务（FastAPI）路由、鉴权与异步任务测试；不调用真实模型。"""
import json
import re
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from core import webapp  # noqa: E402


@pytest.fixture(autouse=True)
def _auth_off(monkeypatch):
    """业务路由测试默认关闭认证；认证行为由 tests/test_auth.py 覆盖。"""
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "off")
    monkeypatch.setenv("CHECK_MENTOR_SECURE_COOKIES", "0")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REVIEWER_PASSWORD", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REVIEWER_USERNAME", raising=False)


def _seed_teacher(root: Path, teacher: str) -> None:
    data_root = root / "data" / teacher
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "p1.md": {
                    "title": "Paper One",
                    "authors": ["Alice"],
                    "doi": "10.1234/p1",
                    "publish_date": "2025-01",
                    "venue": "Nature",
                    "is_core_journal": True,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{teacher}_final_report.md").write_text(
        "# 学术画像报告\n\n## 研究方向\n\n拓扑物态。\n", encoding="utf-8"
    )


def test_list_teachers_uses_department_directory(tmp_path: Path):
    _seed_teacher(tmp_path, "李老师")
    (tmp_path / "mnote.txt").write_text(
        "李老师\t理论物理研究所\n", encoding="utf-8"
    )

    teachers = webapp.list_teachers(tmp_path)
    item = next(entry for entry in teachers if entry["name"] == "李老师")

    assert item["department"] == "理论物理研究所"
    assert item["affiliation"] == "理论物理研究所"


def test_list_teachers_prefers_submitted_institute_and_normalizes(tmp_path: Path):
    _seed_teacher(tmp_path, "李老师")
    data_root = tmp_path / "data" / "李老师"
    (data_root / "submission_snapshot.json").write_text(
        json.dumps({"institute": "光学所"}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "mnote.txt").write_text(
        "李老师\t理论物理研究所\n", encoding="utf-8"
    )

    item = next(
        entry for entry in webapp.list_teachers(tmp_path)
        if entry["name"] == "李老师"
    )

    assert item["department"] == "现代光学研究所"
    assert item["affiliation"] == "现代光学研究所"


def test_list_teachers_falls_back_to_directory_for_generic_institute(tmp_path: Path):
    _seed_teacher(tmp_path, "李老师")
    data_root = tmp_path / "data" / "李老师"
    (data_root / "submission_snapshot.json").write_text(
        json.dumps({"institute": "北京大学物理学院"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "mnote.txt").write_text(
        "李老师\t理论物理研究所\n", encoding="utf-8"
    )

    item = next(
        entry for entry in webapp.list_teachers(tmp_path)
        if entry["name"] == "李老师"
    )

    assert item["department"] == "理论物理研究所"


def _fake_run_pdf_report(*, input_path, teacher, workspace_root, **kwargs):
    root = Path(workspace_root)
    name = teacher or "自动老师"
    _seed_teacher(root, name)
    report = root / "output" / f"{name}_final_report.md"
    dashboard = root / "output" / f"{name}_dashboard.html"
    dashboard.write_text(f"<html><body>{name}</body></html>", encoding="utf-8")
    return {
        "status": "success",
        "teacher": name,
        "report": str(report),
        "dashboard": str(dashboard),
        "counts": {"main": 1, "ref1": 0, "cited": 0},
        "input_path": str(input_path),
    }


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = client.get(f"/api/jobs/{job_id}")
        assert response.status_code == 200
        job = response.json()
        if job["status"] in ("success", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish in time")


def test_index_health_and_empty_teacher_list(tmp_path):
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "<script src=" not in index.text
        assert "导师主页与学术画像" in index.text
        assert 'id="home-grid"' in index.text
        assert "activeApproval" in index.text
        assert "data-approval" in index.text
        assert "timeZone: 'Asia/Shanghai'" in index.text
        assert 'id="home-map-panel"' in index.text
        assert 'id="home-starmap-canvas"' in index.text
        assert 'id="home-view-toggle"' in index.text
        assert "北京大学物理学院 · 导师星图" in index.text
        assert "重建全部主页" in index.text
        assert 'id="upload-form"' not in index.text
        assert 'id="queue-body"' not in index.text
        assert 'id="teacher-body"' not in index.text
        assert 'id="change-form"' not in index.text
        assert "Srusru6/Check-Mentor-finnal" in index.text

        upload = client.get("/upload")
        assert upload.status_code == 200
        assert "上传与生成" in upload.text
        assert "处理队列" in upload.text
        assert 'id="queue-body"' in upload.text
        assert "批量提交" in upload.text
        assert 'id="upload-form"' in upload.text
        assert 'id="home-grid"' not in upload.text

        review = client.get("/review")
        assert review.status_code == 200
        assert "审核工作台" in review.text
        assert 'id="teacher-body"' in review.text
        assert 'id="queue-body"' not in review.text

        health = client.get("/healthz").json()
        assert health["status"] == "ok"

        data = client.get("/api/teachers").json()
        assert data == {"teachers": [], "count": 0}


def test_teacher_list_dashboard_and_report(tmp_path):
    _seed_teacher(tmp_path, "张三")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        listing = client.get("/api/teachers").json()
        assert listing["count"] == 1
        teacher = listing["teachers"][0]
        assert teacher["name"] == "张三"
        assert teacher["papers"] == 1
        assert teacher["has_report"] is True
        assert teacher["has_homepage"] is False
        assert teacher["has_dashboard"] is False

        # 首次访问按需生成非官方主页（规则回退，不调用模型）
        homepage = client.get("/home/张三")
        assert homepage.status_code == 200
        assert "张三" in homepage.text
        assert "非官方" in homepage.text
        assert (tmp_path / "output" / "张三_homepage.html").is_file()
        teacher = client.get("/api/teachers").json()["teachers"][0]
        assert teacher["has_homepage"] is True

        # 首次访问按需生成数据看板
        dashboard = client.get("/dashboard/张三")
        assert dashboard.status_code == 200
        assert "张三" in dashboard.text
        assert (tmp_path / "output" / "张三_dashboard.html").is_file()

        report = client.get("/report/张三")
        assert report.status_code == 200
        assert "<h1>学术画像报告</h1>" in report.text

        download = client.get("/report/张三/download")
        assert download.status_code == 200
        assert download.text.startswith("# 学术画像报告")


def test_report_page_escapes_raw_html(tmp_path):
    _seed_teacher(tmp_path, "注入老师")
    report = tmp_path / "output" / "注入老师_final_report.md"
    report.write_text(
        "# 报告\n\n<script>alert(1)</script>\n\n<img src=x onerror=alert(2)>\n",
        encoding="utf-8",
    )
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/report/注入老师")
        assert page.status_code == 200
        assert "<script>alert(1)</script>" not in page.text
        assert "<img src=x" not in page.text
        assert "&lt;script&gt;" in page.text


def test_upload_runs_background_job(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_run_pdf_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze",
            files={"files": ("submission.pdf", b"%PDF-1.4 demo", "application/pdf")},
            data={"teacher": "李老师", "test_mode": "true"},
        )
        assert response.status_code == 202
        job = response.json()
        assert job["status"] == "queued"

        done = _wait_for_job(client, job["id"])
        assert done["status"] == "success"
        assert done["counts"]["main"] == 1
        assert done["dashboard_url"] == "/dashboard/%E6%9D%8E%E8%80%81%E5%B8%88"
        assert (tmp_path / "output" / "李老师_final_report.md").is_file()

        teachers = client.get("/api/teachers").json()["teachers"]
        assert any(item["name"] == "李老师" for item in teachers)


def test_upload_auto_generates_homepage(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_run_pdf_report)
    monkeypatch.setenv("CHECK_MENTOR_AUTO_HOMEPAGE", "1")
    calls = []

    def fake_build_homepage(teacher, workspace_root=None, **kwargs):
        calls.append(teacher)
        target = Path(workspace_root) / "output" / f"{teacher}_homepage.html"
        target.write_text("<html><body>自动主页</body></html>", encoding="utf-8")
        return target

    monkeypatch.setattr(webapp, "build_homepage", fake_build_homepage)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze",
            files={"files": ("submission.pdf", b"%PDF-1.4 demo", "application/pdf")},
            data={"teacher": "李老师"},
        )
        assert response.status_code == 202
        done = _wait_for_job(client, response.json()["id"])

        assert done["status"] == "success"
        assert calls == ["李老师"]
        assert (tmp_path / "output" / "李老师_homepage.html").is_file()


def test_homepage_job_generates_unofficial_page(tmp_path, monkeypatch):
    _seed_teacher(tmp_path, "李老师")

    def fake_build_homepage(teacher, workspace_root=None, **kwargs):
        target = Path(workspace_root) / "output" / f"{teacher}_homepage.html"
        target.write_text(
            f"<html><body>{teacher} 非官方主页</body></html>", encoding="utf-8"
        )
        return target

    monkeypatch.setattr(webapp, "build_homepage", fake_build_homepage)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/teachers/李老师/homepage", json={"include_web": False}
        )
        assert response.status_code == 202
        job = response.json()
        assert job["kind"] == "homepage"
        assert job["status"] == "queued"

        done = _wait_for_job(client, job["id"])
        assert done["status"] == "success"
        assert done["homepage_url"] == "/home/%E6%9D%8E%E8%80%81%E5%B8%88"
        assert (tmp_path / "output" / "李老师_homepage.html").is_file()

        home = client.get("/home/李老师")
        assert home.status_code == 200
        assert "非官方主页" in home.text


def test_upload_requires_token_when_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_run_pdf_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "token")
    monkeypatch.setenv("CHECK_MENTOR_API_TOKEN", "s3cret")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        files = {"files": ("a.pdf", b"%PDF-1.4", "application/pdf")}
        denied = client.post("/api/analyze", files=files, data={"teacher": "王老师"})
        assert denied.status_code == 401

        accepted = client.post(
            "/api/analyze",
            files=files,
            data={"teacher": "王老师"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert accepted.status_code == 202
        job_id = accepted.json()["id"]

        assert client.get(f"/api/jobs/{job_id}").status_code == 401
        authed = client.get(
            f"/api/jobs/{job_id}", headers={"Authorization": "Bearer s3cret"}
        )
        assert authed.status_code == 200
        _wait_for_job_with_token(client, job_id)


def _wait_for_job_with_token(client: TestClient, job_id: str, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    headers = {"Authorization": "Bearer s3cret"}
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("success", "failed"):
            assert job["status"] == "success"
            return
        time.sleep(0.05)
    raise AssertionError("job did not finish in time")


def test_upload_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_run_pdf_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHECK_MENTOR_MAX_UPLOAD_MB", "1")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        too_large = client.post(
            "/api/analyze",
            files={"files": ("big.pdf", b"x" * (1024 * 1024 + 10), "application/pdf")},
            data={"teacher": "大文件"},
        )
        assert too_large.status_code == 413


def test_multi_file_requires_teacher(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze",
            files=[
                ("files", ("a.pdf", b"%PDF-1.4 a", "application/pdf")),
                ("files", ("b.pdf", b"%PDF-1.4 b", "application/pdf")),
            ],
        )
        assert response.status_code == 400
        assert "教师姓名" in response.json()["detail"]


def _seed_snapshot(root: Path, teacher: str) -> None:
    data_root = root / "data" / teacher
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": "submission.json",
                "teacher": teacher,
                "institute": "物理学院",
                "requirements": "聚焦拓扑量子物态。\n发展低温量子输运测量。",
                "profile": "课题组研究低维量子材料。",
                "publications": [
                    {
                        "title": "Paper One",
                        "doi": "10.1234/p1",
                        "importance": "代表工作",
                        "role": "main",
                    },
                    {
                        "title": "Paper Two",
                        "doi": "10.1234/p2",
                        "importance": "补充工作",
                        "role": "main",
                    },
                ],
                "files": ["submission.json", "paper-one.pdf"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{teacher}_final_report.md").write_text(
        "# 学术画像报告\n\n## 研究方向\n\n聚焦拓扑量子物态与低温量子输运测量。\n\n"
        "## 参考论文\n\n- [Paper One](https://doi.org/10.1234/p1)\n",
        encoding="utf-8",
    )


def _fake_regenerate(teacher, workspace_root, **kwargs):
    root = Path(workspace_root)
    _seed_snapshot(root, teacher)
    return {
        "status": "success",
        "teacher": teacher,
        "report": str(root / "output" / f"{teacher}_final_report.md"),
        "dashboard": str(root / "output" / f"{teacher}_dashboard.html"),
        "counts": {"main": 2, "ref1": 0, "cited": 0},
    }


def test_review_page_shows_submission_vs_report(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    _seed_snapshot(tmp_path, "张老师")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/review/张老师")
        assert page.status_code == 200
        assert "教师提交内容" in page.text
        assert "生成报告" in page.text
        assert "10.1234/p1" in page.text
        assert "代表工作" in page.text
        assert "可能未覆盖" in page.text
        assert "阅读模式" in page.text
        assert "编辑报告" in page.text
        assert "一键生成报告" not in page.text

        listing = client.get("/api/teachers").json()["teachers"]
        teacher = next(item for item in listing if item["name"] == "张老师")
        assert teacher["has_snapshot"] is True
        assert teacher["review_url"] == "/review/%E5%BC%A0%E8%80%81%E5%B8%88"


def test_report_editor_and_version_history(tmp_path):
    _seed_snapshot(tmp_path, "编辑老师")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/report/编辑老师/edit")
        assert page.status_code == 200
        assert "保存新版本" in page.text
        assert "AI 协同修改" in page.text
        assert "下载 Skill" in page.text
        assert "滚动同步" in page.text
        assert "data-src-start" in page.text

        preview = client.post(
            "/api/reports/编辑老师/preview",
            json={"content": "# 标题\n\n正文段落。\n"},
        )
        assert preview.status_code == 200
        assert 'data-src-start="0"' in preview.json()["html"]
        assert 'data-src-start="2"' in preview.json()["html"]

        versions = client.get("/api/reports/编辑老师/versions").json()
        assert versions["latest_version"] == 1
        latest = versions["latest_version"]

        saved = client.post(
            "/api/reports/编辑老师/versions",
            json={
                "content": "# 新报告\n\n## 一、核心研究贡献\n\n更新后的正文。\n",
                "message": "测试修改",
                "base_version": latest,
            },
        )
        assert saved.status_code == 201
        assert saved.json()["version"] == 2
        assert saved.json()["author"] == "local"

        history = client.get("/api/reports/编辑老师/versions").json()
        assert history["latest_version"] == 2
        assert len(history["versions"]) == 2

        restored = client.post(
            "/api/reports/编辑老师/versions/1/restore",
            json={"message": "回退测试"},
        )
        assert restored.status_code == 201
        assert restored.json()["version"] == 3
        report = (tmp_path / "output" / "编辑老师_final_report.md").read_text(
            encoding="utf-8"
        )
        assert "研究方向" in report

        skill = client.get("/api/teachers/编辑老师/skill")
        assert skill.status_code == 200
        assert skill.headers["content-type"].startswith("application/zip")
        assert skill.content[:2] == b"PK"

        admin_page = client.get("/admin/users")
        assert admin_page.status_code == 200
        created = client.post(
            "/api/admin/users",
            json={
                "username": "reviewer2",
                "password": "a-strong-password-2026",
                "role": "editor",
            },
        )
        assert created.status_code == 201
        assert created.json()["can_edit"] is True
        users = client.get("/api/admin/users").json()["users"]
        assert any(
            item["username"] == "reviewer2" and item["can_edit"]
            for item in users
        )


def test_version_save_rejects_stale_base_version(tmp_path):
    _seed_snapshot(tmp_path, "冲突老师")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        first = client.post(
            "/api/reports/冲突老师/versions",
            json={
                "content": "# 新报告\n\n## 一、核心研究贡献\n\n第一次。\n",
                "base_version": 1,
            },
        )
        assert first.status_code == 201
        stale = client.post(
            "/api/reports/冲突老师/versions",
            json={
                "content": "# 新报告\n\n## 一、核心研究贡献\n\n第二次。\n",
                "base_version": 1,
            },
        )
        assert stale.status_code == 409


def test_review_light_theme_covers_forms_and_report_blocks(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    _seed_snapshot(tmp_path, "浅色老师")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/review/浅色老师")
        assert page.status_code == 200
        css = page.text
        assert ".comment-form input[type=text]" in css
        assert ".raw-report-text" in css
        assert ".change-block.old" in css
        assert ".change-block.old{background:#fdf1f2;border:1px solid #f3cfd5}" in css
        assert ".change-block.new{background:#eefaf6;border:1px solid #cdeee4}" in css
        assert "header.top{background:#fff" in css
        assert "#050505" not in css


def test_review_marks_supplemented_papers(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    _seed_snapshot(tmp_path, "补充老师")
    data_root = tmp_path / "data" / "补充老师"
    main_dir = data_root / "main"
    main_dir.mkdir(parents=True)
    (main_dir / "supp_1.md").write_text("# Supplement\n\nAbstract.", encoding="utf-8")
    (data_root / "supplement_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "teacher": "补充老师",
                "target": 20,
                "papers": [
                    {
                        "stem": "supp_1",
                        "title": "Auto Supplemented Paper",
                        "doi": "10.1234/supp",
                        "publish_date": "2026",
                        "venue": "Nature",
                        "authors": ["补充老师"],
                        "supplement_source": "openalex",
                        "supplement_status": "abstract",
                        "supplement_note": "公开发表记录自动补充",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/review/补充老师")
        assert page.status_code == 200
        assert "自动补充论文" in page.text
        assert "Auto Supplemented Paper" in page.text
        assert "自动补充" in page.text
        assert "非教师提交" in page.text
        assert "10.1234/supp" in page.text


def test_review_escapes_untrusted_content(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    _seed_snapshot(tmp_path, "注入老师")
    data_root = tmp_path / "data" / "注入老师"
    snapshot = json.loads(
        (data_root / "submission_snapshot.json").read_text(encoding="utf-8")
    )
    snapshot["publications"][0]["importance"] = "<img src=x onerror=alert(1)>"
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False), encoding="utf-8"
    )
    report = tmp_path / "output" / "注入老师_final_report.md"
    report.write_text("# 报告\n\n<script>alert(2)</script>\n", encoding="utf-8")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/review/注入老师")
        assert page.status_code == 200
        assert "<img src=x" not in page.text
        assert "<script>alert(2)</script>" not in page.text
        assert "&lt;img src=x" in page.text


def test_review_requires_token_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "token")
    monkeypatch.setenv("CHECK_MENTOR_API_TOKEN", "s3cret")
    _seed_snapshot(tmp_path, "私有老师")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert client.get("/review/私有老师").status_code == 401
        page = client.get("/review/私有老师?token=s3cret")
        assert page.status_code == 200
        assert "教师提交内容" in page.text


def test_regenerate_endpoint_uses_existing_data(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "regenerate_report", _fake_regenerate)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    (tmp_path / "data" / "李老师").mkdir(parents=True)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post("/api/teachers/李老师/generate", data={"test_mode": "true"})
        assert response.status_code == 202
        job = response.json()
        assert job["kind"] == "regenerate"
        assert job["status"] == "queued"

        done = _wait_for_job(client, job["id"])
        assert done["status"] == "success"
        assert done["kind"] == "regenerate"
        assert done["review_url"] == "/review/%E6%9D%8E%E8%80%81%E5%B8%88"
        assert (tmp_path / "output" / "李老师_final_report.md").is_file()


def test_regenerate_endpoint_validates_teacher_and_token(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "regenerate_report", _fake_regenerate)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "token")
    monkeypatch.setenv("CHECK_MENTOR_API_TOKEN", "s3cret")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        denied = client.post("/api/teachers/李老师/generate")
        assert denied.status_code == 401

        missing = client.post(
            "/api/teachers/李老师/generate",
            headers={"Authorization": "Bearer s3cret"},
        )
        assert missing.status_code == 404

        traversal = client.post(
            "/api/teachers/../etc/generate",
            headers={"Authorization": "Bearer s3cret"},
        )
        assert traversal.status_code in (404, 405)


@pytest.mark.parametrize("name", ["../etc", "a/b", "a\\b", "..", ""])
def test_safe_teacher_rejects_path_traversal(name):
    with pytest.raises(Exception):
        webapp.safe_teacher(name)


# ---------------------------------------------------------------------------
# 教师通过状态
# ---------------------------------------------------------------------------


def test_teacher_status_defaults_and_update(tmp_path):
    from core.teacher_status import TeacherStatusStore

    _seed_teacher(tmp_path, "张三")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        listing = client.get("/api/teachers").json()["teachers"]
        item = next(t for t in listing if t["name"] == "张三")
        assert item["approved"] is False
        assert item["status_updated_by"] == ""
        assert item["status_updated_at"] == ""

        updated = client.post(
            "/api/teachers/张三/status", json={"approved": True}
        )
        assert updated.status_code == 200
        record = updated.json()
        assert record["approved"] is True
        assert record["updated_by"] == "admin"

        item = next(
            t
            for t in client.get("/api/teachers").json()["teachers"]
            if t["name"] == "张三"
        )
        assert item["approved"] is True
        assert item["status_updated_by"] == "admin"
        assert item["status_updated_at"]

        # 表单字符串也支持
        assert client.post(
            "/api/teachers/张三/status", data={"approved": "false"}
        ).json()["approved"] is False

        assert client.post(
            "/api/teachers/张三/status", json={"approved": "maybe"}
        ).status_code == 400
        assert client.post(
            "/api/teachers/不存在/status", json={"approved": True}
        ).status_code == 404

    store = TeacherStatusStore(
        tmp_path / "runtime" / "reviews" / "teacher_status.db"
    )
    assert store.get("张三")["approved"] is False
    assert store.get("张三")["updated_by"] == "admin"


# ---------------------------------------------------------------------------
# 删除教师画像
# ---------------------------------------------------------------------------


def test_delete_teacher_removes_profile_and_related_records(tmp_path):
    from core.teacher_status import TeacherStatusStore

    teacher = "删除测试老师"
    _seed_teacher(tmp_path, teacher)
    output = tmp_path / "output"
    (output / f"{teacher}_dashboard.html").write_text("<html></html>", encoding="utf-8")
    (output / f"{teacher}_homepage.html").write_text("<html></html>", encoding="utf-8")
    (output / f"{teacher}_report_run.json").write_text("{}", encoding="utf-8")

    store = TeacherStatusStore(tmp_path / "runtime" / "reviews" / "teacher_status.db")
    store.set_status(teacher, True, updated_by="admin")

    job_id = "aabbccdd1122"
    jobs_dir = tmp_path / "runtime" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / f"{job_id}.json").write_text(
        json.dumps(
            {
                "id": job_id,
                "kind": "analyze",
                "status": "success",
                "teacher": teacher,
                "filename": "submission.zip",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    upload_dir = tmp_path / "runtime" / "uploads" / job_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    (upload_dir / "x.zip").write_bytes(b"zip")

    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        wrong = client.request(
            "DELETE",
            f"/api/teachers/{teacher}",
            json={"confirm": "错误姓名"},
        )
        assert wrong.status_code == 400
        assert (tmp_path / "data" / teacher).is_dir()

        response = client.request(
            "DELETE",
            f"/api/teachers/{teacher}",
            json={"confirm": teacher},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["ok"] is True
        assert result["deleted_jobs"] == [job_id]
        assert all(t["name"] != teacher for t in client.get("/api/teachers").json()["teachers"])
        assert not (tmp_path / "data" / teacher).exists()
        assert not (output / f"{teacher}_final_report.md").exists()
        assert not (output / f"{teacher}_dashboard.html").exists()
        assert not (output / f"{teacher}_homepage.html").exists()
        assert not (output / f"{teacher}_report_run.json").exists()
        assert not (jobs_dir / f"{job_id}.json").exists()
        assert not upload_dir.exists()

    assert store.get(teacher)["approved"] is False


def test_delete_teacher_rejects_active_job(tmp_path):
    teacher = "运行中老师"
    _seed_teacher(tmp_path, teacher)
    job_id = "11223344aabb"
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        jobs_dir = tmp_path / "runtime" / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "id": job_id,
                    "kind": "analyze",
                    "status": "running",
                    "teacher": teacher,
                    "filename": "submission.zip",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        response = client.request(
            "DELETE",
            f"/api/teachers/{teacher}",
            json={"confirm": teacher},
        )
        assert response.status_code == 409
        assert (tmp_path / "data" / teacher).is_dir()


# ---------------------------------------------------------------------------
# 批量上传与处理队列
# ---------------------------------------------------------------------------


def _fake_batch_report(*, input_path, teacher, workspace_root, **kwargs):
    """批量测试用：以文件名作为教师名，模拟每份提交独立生成。"""
    root = Path(workspace_root)
    name = teacher or Path(input_path).stem
    _seed_teacher(root, name)
    return {
        "status": "success",
        "teacher": name,
        "report": str(root / "output" / f"{name}_final_report.md"),
        "dashboard": str(root / "output" / f"{name}_dashboard.html"),
        "counts": {"main": 1, "ref1": 0, "cited": 0},
    }


def test_batch_upload_creates_one_job_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_batch_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze/batch",
            files=[
                ("files", ("alpha.pdf", b"%PDF-1.4 alpha", "application/pdf")),
                ("files", ("beta.pdf", b"%PDF-1.4 beta", "application/pdf")),
            ],
            data={"test_mode": "true"},
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["count"] == 2
        assert len({job["batch_id"] for job in payload["jobs"]}) == 1
        ids = [job["id"] for job in payload["jobs"]]
        assert len(set(ids)) == 2

        for job_id in ids:
            done = _wait_for_job(client, job_id)
            assert done["status"] == "success"
            assert done["batch_id"] == payload["batch_id"]

        assert (tmp_path / "output" / "alpha_final_report.md").is_file()
        assert (tmp_path / "output" / "beta_final_report.md").is_file()


def test_queue_endpoint_reports_positions(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def _slow_report(*, input_path, teacher, workspace_root, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            started.set()
            release.wait(10)
        return _fake_batch_report(
            input_path=input_path,
            teacher=teacher,
            workspace_root=workspace_root,
            **kwargs,
        )

    monkeypatch.setattr(webapp, "run_pdf_report", _slow_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHECK_MENTOR_JOB_WORKERS", "1")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze/batch",
            files=[
                ("files", ("one.pdf", b"%PDF-1.4 one", "application/pdf")),
                ("files", ("two.pdf", b"%PDF-1.4 two", "application/pdf")),
                ("files", ("three.pdf", b"%PDF-1.4 three", "application/pdf")),
            ],
            data={"test_mode": "true"},
        )
        assert response.status_code == 202
        ids = [job["id"] for job in response.json()["jobs"]]
        assert started.wait(5)

        snapshot = client.get("/api/queue").json()
        assert snapshot["workers"] == 1
        assert snapshot["counts"]["running"] == 1
        assert snapshot["counts"]["queued"] == 2
        assert [job["queue_position"] for job in snapshot["queued"]] == [1, 2]
        assert snapshot["running"][0]["queue_position"] is None
        assert snapshot["queued"][0]["queue_total"] == 2

        jobs_payload = client.get("/api/jobs?limit=10").json()
        assert jobs_payload["queue_total"] == 2
        queued = [job for job in jobs_payload["jobs"] if job["status"] == "queued"]
        assert len(queued) == 2

        release.set()
        for job_id in ids:
            assert _wait_for_job(client, job_id)["status"] == "success"

        idle = client.get("/api/queue").json()
        assert idle["counts"]["queued"] == 0
        assert idle["counts"]["running"] == 0
        assert idle["counts"]["success"] == 3
        assert len(idle["recent"]) == 3


def test_batch_upload_rejects_uniform_teacher(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze/batch",
            files=[
                ("files", ("a.pdf", b"%PDF-1.4 a", "application/pdf")),
                ("files", ("b.pdf", b"%PDF-1.4 b", "application/pdf")),
            ],
            data={"teacher": "张三"},
        )
        assert response.status_code == 400
        assert "教师姓名" in response.json()["detail"]
        assert client.get("/api/queue").json()["counts"]["queued"] == 0


def test_batch_upload_respects_file_count_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHECK_MENTOR_MAX_BATCH_FILES", "2")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/api/analyze/batch",
            files=[
                ("files", ("a.pdf", b"%PDF-1.4 a", "application/pdf")),
                ("files", ("b.pdf", b"%PDF-1.4 b", "application/pdf")),
                ("files", ("c.pdf", b"%PDF-1.4 c", "application/pdf")),
            ],
        )
        assert response.status_code == 400
        assert "最多 2 个文件" in response.json()["detail"]


def test_markdown_source_map_marks_blocks_and_moves_footnotes():
    text = (
        "# 标题\n\n"
        "正文段落。\n\n"
        "> 一段引用。\n\n"
        "- 条目一\n"
        "- 条目二\n\n"
        "## 参考文献\n\n"
        "[^1]: 脚注内容。\n\n"
        "---\n\n"
        "## 附录\n\n"
        "附录正文。\n"
    )
    blocks = webapp._markdown_source_blocks(text)
    assert [(block["kind"], block["start"]) for block in blocks] == [
        ("heading", 0),
        ("paragraph", 2),
        ("blockquote", 4),
        ("list", 6),
        ("heading", 9),
        ("footnote", 11),
        ("hr", 13),
        ("heading", 15),
        ("paragraph", 17),
    ]

    html = webapp._markdown_preview_html(text)
    assert re.search(
        r'<h1(?=[^>]*data-src-start="0")(?=[^>]*data-src-end="0")[^>]*>',
        html,
    )
    assert re.search(r'<blockquote[^>]*data-src-start="4"', html)
    assert 'data-src-start="6"' in html and 'data-src-end="7"' in html
    assert html.index('data-src-start="11"') < html.index("<hr")
    assert 'data-src-nested="1"' in html


def test_admin_activity_page_shows_changes_usage_and_luna(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA", "5")
    _seed_snapshot(tmp_path, "编辑老师")
    app = webapp.create_app(tmp_path)
    cfg = app.state.settings
    cfg.auth.create_user("editor", "correct horse battery staple", role="user", can_edit=True)
    cfg.versions.save(
        "编辑老师",
        "# 报告\n\n## 研究方向\n\n人工修改后的正文。\n",
        author="editor",
        message="人工补充研究方向",
    )
    cfg.ai_usage.record(
        "editor",
        teacher="编辑老师",
        model="openai/gpt-6-luna",
        total_tokens=321,
        duration_ms=1200,
    )

    with TestClient(app) as client:
        page = client.get("/admin/activity")
        assert page.status_code == 200
        assert "使用审计" in page.text
        assert "用户提交与 AI 额度" in page.text
        assert "editor" in page.text
        assert "人工补充研究方向" in page.text
        assert "openai/gpt-6-luna" in page.text
        assert "已确认是 Luna" in page.text
        assert "1</b> / 5" in page.text


def test_ai_edit_uses_luna_and_enforces_monthly_quota(tmp_path, monkeypatch):
    _seed_snapshot(tmp_path, "编辑老师")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL_FRONT", "openai/gpt-6-luna")
    monkeypatch.setenv("CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA", "1")

    class FakeResult:
        content = "# 报告\n\n## 研究方向\n\nAI 修改后的正文。\n"
        response_metadata = {
            "model_name": "openai/gpt-6-luna",
            "token_usage": {
                "prompt_tokens": 120,
                "completion_tokens": 80,
                "total_tokens": 200,
            },
        }

    class FakeLLM:
        def invoke(self, _messages):
            return FakeResult()

    monkeypatch.setattr("core.llm.create_front_llm", lambda: FakeLLM())
    app = webapp.create_app(tmp_path)
    content = "# 报告\n\n## 研究方向\n\n原始正文。\n"

    with TestClient(app) as client:
        first = client.post(
            "/api/reports/编辑老师/ai-edit",
            json={"content": content, "instruction": "压缩研究方向"},
        )
        assert first.status_code == 200
        payload = first.json()
        assert payload["model"] == "openai/gpt-6-luna"
        assert payload["usage"]["used"] == 1
        assert payload["usage"]["quota"] == 1
        assert payload["usage"]["remaining"] == 0
        assert "AI 修改后的正文" in payload["content"]

        usage = app.state.settings.ai_usage.list_recent(5)
        assert len(usage) == 1
        assert usage[0]["model"] == "openai/gpt-6-luna"
        assert usage[0]["total_tokens"] == 200
        assert usage[0]["status"] == "success"

        second = client.post(
            "/api/reports/编辑老师/ai-edit",
            json={"content": content, "instruction": "再改一次"},
        )
        assert second.status_code == 429
        assert "额度已用完" in second.json()["detail"]


def test_china_timezone_is_used_in_page_javascript():
    from core.time_display import format_china_time

    assert format_china_time("2026-12-04T06:20:19+00:00") == "2026-12-04 14:20"
    assert format_china_time("2026-12-04 06:20") == "2026-12-04 14:20"
    assert format_china_time("") == "—"


def test_brand_assets_and_favicon_are_available(tmp_path):
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert 'src="/assets/logo-mark.svg"' in index.text
        assert 'href="/favicon.svg"' in index.text
        assert 'href="/site.webmanifest"' in index.text

        favicon = client.get("/favicon.ico")
        assert favicon.status_code == 200
        assert favicon.headers["content-type"].startswith("image/")
        svg = client.get("/favicon.svg")
        assert svg.status_code == 200
        assert svg.headers["content-type"].startswith("image/svg")

        mark = client.get("/assets/logo-mark.svg")
        assert mark.status_code == 200
        assert mark.text.lstrip().startswith("<svg")
        banner = client.get("/assets/logo-banner.png")
        assert banner.status_code == 200
        assert banner.headers["content-type"] == "image/png"



def test_public_branding_is_accessible_without_login(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "session")
    monkeypatch.setenv("CHECK_MENTOR_SECURE_COOKIES", "0")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REVIEWER_PASSWORD", raising=False)
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        login = client.get("/login")
        assert login.status_code == 200
        assert 'src="/assets/logo-mark.svg"' in login.text
        assert 'href="/favicon.ico"' in login.text
        assert client.get("/assets/logo-mark.svg").status_code == 200
        assert client.get("/favicon.ico").status_code == 200
