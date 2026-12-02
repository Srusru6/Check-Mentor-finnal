"""Web 服务（FastAPI）路由、鉴权与异步任务测试；不调用真实模型。"""
import json
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from core import webapp  # noqa: E402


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
        assert "学术画像报告服务" in index.text
        assert "<script src=" not in index.text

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
        assert teacher["has_dashboard"] is False

        # 首次访问按需生成 Dashboard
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


def test_upload_requires_token_when_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "run_pdf_report", _fake_run_pdf_report)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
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
        assert "一键生成报告" in page.text

        listing = client.get("/api/teachers").json()["teachers"]
        teacher = next(item for item in listing if item["name"] == "张老师")
        assert teacher["has_snapshot"] is True
        assert teacher["review_url"] == "/review/%E5%BC%A0%E8%80%81%E5%B8%88"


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
