"""审核修改建议：存储、管理员审核与报告应用测试。"""
import json
import re
from pathlib import Path

import pytest

from core import auth
from core.report_versions import ReportVersionStore
from core.review_changes import ReviewChangeError, ReviewChangeStore

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from core import webapp  # noqa: E402

PASSWORD = "correct horse battery staple"
LOGIN_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
META_CSRF_RE = re.compile(r'name="csrf-token" content="([^"]*)"')


@pytest.fixture(autouse=True)
def _fast_auth_env(monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "session")
    monkeypatch.setenv("CHECK_MENTOR_SECURE_COOKIES", "0")
    monkeypatch.setenv("CHECK_MENTOR_REVIEWER_PASSWORD", "review2026")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_ALLOW_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REQUIRE_HTTPS", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_USER", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD_FILE", raising=False)
    monkeypatch.setattr(auth, "PASSWORD_N", 2**12)
    monkeypatch.setattr(auth, "PASSWORD_R", 8)
    monkeypatch.setattr(auth, "PASSWORD_P", 1)


def _store(root: Path) -> ReviewChangeStore:
    return ReviewChangeStore(root / "runtime" / "reviews" / "changes.db")


def _report(root: Path, teacher: str = "张三") -> Path:
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{teacher}_final_report.md"
    path.write_text(
        "# 学术画像报告\n\n## 研究方向\n\n研究拓扑物态。\n", encoding="utf-8"
    )
    return path


def _seed_teacher(root: Path, teacher: str = "张三") -> None:
    data_root = root / "data" / teacher
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps({"p1.md": {"title": "Paper One"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    _report(root, teacher)


def _login(client: TestClient, username: str, password: str):
    page = client.get("/login")
    match = LOGIN_CSRF_RE.search(page.text)
    assert match, page.text
    return client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": match.group(1),
            "next": "/",
        },
        follow_redirects=False,
    )


def _reviewer_login(client: TestClient, password: str):
    page = client.get("/login")
    match = LOGIN_CSRF_RE.search(page.text)
    assert match, page.text
    return client.post(
        "/login",
        data={
            "login_as": "reviewer",
            "password": password,
            "csrf_token": match.group(1),
            "next": "/",
        },
        follow_redirects=False,
    )


def _csrf(client: TestClient) -> str:
    page = client.get("/")
    assert page.status_code == 200
    match = META_CSRF_RE.search(page.text)
    assert match
    return match.group(1)


# ---------------------------------------------------------------------------
# 存储与应用
# ---------------------------------------------------------------------------


def test_add_lists_pending_and_validates(tmp_path):
    store = _store(tmp_path)
    change = store.add(
        "张三", "审核员", mode="append", new_text="补充内容", reason="说明"
    )
    assert change["status"] == "pending"
    assert change["mode"] == "append"
    assert store.count_pending() == 1
    assert store.count_pending("张三") == 1
    assert store.list_for_teacher("张三")[0]["id"] == change["id"]
    assert store.list_changes("pending")[0]["id"] == change["id"]

    with pytest.raises(ReviewChangeError):
        store.add("张三", "审核员", mode="append", new_text=" ")
    with pytest.raises(ReviewChangeError):
        store.add("张三", "审核员", mode="unknown", new_text="内容")
    with pytest.raises(ReviewChangeError):
        store.add("张三", "审核员", mode="replace", new_text="新内容")
    with pytest.raises(ReviewChangeError):
        store.add(
            "张三", "审核员", mode="replace", old_text="原文", new_text="原文"
        )


def test_apply_replace_updates_report_and_keeps_backup(tmp_path):
    store = _store(tmp_path)
    report = _report(tmp_path)
    change = store.add(
        "张三",
        "审核员",
        mode="replace",
        old_text="研究拓扑物态。",
        new_text="聚焦拓扑量子物态与低温输运。",
    )
    applied = store.apply(
        change["id"],
        report_path=report,
        admin="admin",
        backup_dir=tmp_path / "runtime" / "reviews" / "backups",
    )
    assert applied["status"] == "applied"
    assert applied["reviewed_by"] == "admin"
    content = report.read_text(encoding="utf-8")
    assert "聚焦拓扑量子物态与低温输运。" in content
    assert "研究拓扑物态。" not in content
    backups = list((tmp_path / "runtime" / "reviews" / "backups").glob("*.md"))
    assert backups
    assert "研究拓扑物态。" in backups[0].read_text(encoding="utf-8")

    # 已应用的修改不能再次应用
    with pytest.raises(ReviewChangeError):
        store.apply(change["id"], report_path=report, admin="admin")


def test_apply_append_adds_section_at_end(tmp_path):
    store = _store(tmp_path)
    report = _report(tmp_path)
    change = store.add(
        "张三", "审核员", mode="append", new_text="## 补充说明\n\n新增内容。"
    )
    store.apply(change["id"], report_path=report, admin="admin")
    content = report.read_text(encoding="utf-8")
    assert content.startswith("# 学术画像报告")
    assert "审核修订" in content
    assert content.rstrip().endswith("新增内容。")


def test_apply_replace_conflict_leaves_report_untouched(tmp_path):
    store = _store(tmp_path)
    report = _report(tmp_path)
    change = store.add(
        "张三", "审核员", mode="replace", old_text="不存在的原文", new_text="新内容"
    )
    with pytest.raises(ReviewChangeError) as exc:
        store.apply(change["id"], report_path=report, admin="admin")
    assert exc.value.status_code == 409
    assert store.get(change["id"])["status"] == "pending"
    assert "研究拓扑物态。" in report.read_text(encoding="utf-8")


def test_apply_requires_unique_match(tmp_path):
    store = _store(tmp_path)
    report = _report(tmp_path)
    report.write_text("# 报告\n\n重复。\n\n重复。\n", encoding="utf-8")
    change = store.add(
        "张三", "审核员", mode="replace", old_text="重复。", new_text="唯一。"
    )
    with pytest.raises(ReviewChangeError) as exc:
        store.apply(change["id"], report_path=report, admin="admin")
    assert "出现 2 次" in str(exc.value)
    assert store.get(change["id"])["status"] == "pending"


def test_reject_keeps_report_and_cannot_reapply(tmp_path):
    store = _store(tmp_path)
    report = _report(tmp_path)
    change = store.add("张三", "审核员", mode="append", new_text="不会生效")
    rejected = store.reject(change["id"], admin="admin", note="不需要")
    assert rejected["status"] == "rejected"
    assert rejected["review_note"] == "不需要"
    assert "不会生效" not in report.read_text(encoding="utf-8")
    with pytest.raises(ReviewChangeError):
        store.reject(change["id"], admin="admin")
    with pytest.raises(ReviewChangeError):
        store.apply(change["id"], report_path=report, admin="admin")


# ---------------------------------------------------------------------------
# Web 流程：审核员提交 -> 管理员通过并应用
# ---------------------------------------------------------------------------


def test_reviewer_submits_change_admin_applies(tmp_path):
    _seed_teacher(tmp_path)
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _reviewer_login(client, "review2026").status_code == 303
        csrf = _csrf(client)

        review = client.get("/review/张三")
        assert review.status_code == 200
        # 旧修改建议界面已移除，修改统一走可编辑报告页。
        assert 'id="changes"' not in review.text
        assert "修改建议" not in review.text

        created = client.post(
            "/api/reviews/张三/changes",
            json={
                "author": "王老师",
                "mode": "replace",
                "old_text": "研究拓扑物态。",
                "new_text": "聚焦拓扑量子物态与低温输运。",
                "reason": "补充研究方向",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert created.status_code == 201
        change = created.json()
        assert change["status"] == "pending"
        assert change["author"] == "王老师"
        change_id = change["id"]

        # 审核员不能自行应用修改
        forbidden = client.post(
            f"/api/reviews/changes/{change_id}/apply",
            headers={"X-CSRF-Token": csrf},
        )
        assert forbidden.status_code == 403

        # 审核员也不能查看全站待审核列表
        assert client.get("/api/reviews/changes").status_code == 403

        page = client.get("/review/张三")
        assert "修改建议" not in page.text

        # 阅读模式不再展示待审核修改区。
        index = client.get("/review")
        assert "待审核修改" not in index.text
        assert 'data-admin="0"' in index.text

        # 切换为管理员
        client.cookies.clear()
        assert _login(client, "alice", PASSWORD).status_code == 303
        admin_csrf = _csrf(client)

        pending = client.get("/api/reviews/changes?status=pending").json()
        assert pending["count"] == 1
        assert pending["changes"][0]["id"] == change_id
        assert 'data-admin="1"' in client.get("/").text

        applied = client.post(
            f"/api/reviews/changes/{change_id}/apply",
            json={"note": "同意"},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert applied.status_code == 200
        assert applied.json()["status"] == "applied"
        report = (tmp_path / "output" / "张三_final_report.md").read_text(
            encoding="utf-8"
        )
        assert "聚焦拓扑量子物态与低温输运。" in report
        assert "研究拓扑物态。" not in report

        # 已处理的修改不能重复应用
        again = client.post(
            f"/api/reviews/changes/{change_id}/apply",
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert again.status_code == 409


def test_regular_user_cannot_apply_change(tmp_path):
    _seed_teacher(tmp_path)
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("bob", PASSWORD, role="user")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "bob", PASSWORD).status_code == 303
        csrf = _csrf(client)
        created = client.post(
            "/api/reviews/张三/changes",
            json={"mode": "append", "new_text": "普通用户提交的建议"},
            headers={"X-CSRF-Token": csrf},
        )
        assert created.status_code == 201
        change_id = created.json()["id"]

        # 普通用户可以提交建议，但只有管理员可以应用
        forbidden = client.post(
            f"/api/reviews/changes/{change_id}/apply",
            headers={"X-CSRF-Token": csrf},
        )
        assert forbidden.status_code == 403
        assert client.get("/api/reviews/changes").status_code == 403
        report = (tmp_path / "output" / "张三_final_report.md").read_text(
            encoding="utf-8"
        )
        assert "普通用户提交的建议" not in report


def _seed_upload(app, teacher: str = "张三", job_id: str = "a1b2c3d4e5f6") -> str:
    settings = app.state.settings
    job_dir = settings.uploads / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "submission.pdf").write_bytes(b"%PDF-1.4 demo")
    (job_dir / "submission.json").write_text(
        '{"teacher": "张三"}', encoding="utf-8"
    )
    stamp = "2026-01-01T00:00:00+00:00"
    settings.jobs.save(
        {
            "id": job_id,
            "kind": "analyze",
            "status": "success",
            "teacher": teacher,
            "filename": "submission.zip",
            "created_at": stamp,
            "updated_at": stamp,
            "started_at": stamp,
            "finished_at": stamp,
            "counts": {"main": 1, "ref1": 0, "cited": 0},
        }
    )
    return job_id


def test_staff_can_view_teacher_files_and_records(tmp_path):
    _seed_teacher(tmp_path, "张三")
    _seed_teacher(tmp_path, "李老师")
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)
    job_id = _seed_upload(app)

    with TestClient(app) as client:
        assert _reviewer_login(client, "review2026").status_code == 303

        page = client.get("/review/张三")
        assert page.status_code == 200
        assert "上传文件与记录" in page.text
        assert "任务记录（1）" in page.text
        assert "submission.zip" in page.text
        assert "metadata_items.json" in page.text
        assert "submission.pdf" in page.text

        listing = client.get("/api/reviews/张三/files").json()
        assert listing["teacher"] == "张三"
        assert listing["jobs"][0]["id"] == job_id
        assert "metadata_items.json" in {
            item["path"] for item in listing["data_files"]
        }
        assert listing["uploads"][0]["job_id"] == job_id
        assert {item["path"] for item in listing["uploads"][0]["files"]} == {
            "submission.pdf",
            "submission.json",
        }

        data_file = client.get(
            "/api/reviews/张三/files/download",
            params={"scope": "data", "path": "metadata_items.json"},
        )
        assert data_file.status_code == 200
        assert data_file.headers["content-type"].startswith("text/plain")
        assert "Paper One" in data_file.text

        upload_file = client.get(
            "/api/reviews/张三/files/download",
            params={
                "scope": "upload",
                "job": job_id,
                "path": "submission.pdf",
            },
        )
        assert upload_file.status_code == 200
        assert upload_file.headers["content-type"].startswith("application/pdf")

        # 不能跨教师读取上传目录
        mismatch = client.get(
            "/api/reviews/李老师/files/download",
            params={
                "scope": "upload",
                "job": job_id,
                "path": "submission.pdf",
            },
        )
        assert mismatch.status_code == 404

        traversal = client.get(
            "/api/reviews/张三/files/download",
            params={"scope": "data", "path": "../秘密.txt"},
        )
        assert traversal.status_code == 400

        # 管理员同样可见
        client.cookies.clear()
        assert _login(client, "alice", PASSWORD).status_code == 303
        admin_page = client.get("/review/张三")
        assert "上传文件与记录" in admin_page.text
        assert client.get("/api/reviews/张三/files").status_code == 200


def test_regular_user_cannot_view_teacher_files(tmp_path):
    _seed_teacher(tmp_path, "张三")
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("bob", PASSWORD, role="user")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "bob", PASSWORD).status_code == 303
        page = client.get("/review/张三")
        assert page.status_code == 200
        assert "上传文件与记录" not in page.text

        assert client.get("/api/reviews/张三/files").status_code == 403
        assert client.get(
            "/api/reviews/张三/files/download",
            params={"scope": "data", "path": "metadata_items.json"},
        ).status_code == 403


def test_admin_rejects_change_endpoint(tmp_path):
    _seed_teacher(tmp_path)
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "alice", PASSWORD).status_code == 303
        csrf = _csrf(client)
        created = client.post(
            "/api/reviews/张三/changes",
            json={"mode": "append", "new_text": "不会生效的内容"},
            headers={"X-CSRF-Token": csrf},
        )
        assert created.status_code == 201
        change_id = created.json()["id"]

        rejected = client.post(
            f"/api/reviews/changes/{change_id}/reject",
            json={"note": "不需要"},
            headers={"X-CSRF-Token": csrf},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"
        assert rejected.json()["review_note"] == "不需要"
        report = (tmp_path / "output" / "张三_final_report.md").read_text(
            encoding="utf-8"
        )
        assert "不会生效的内容" not in report


def test_reviewer_cannot_delete_teacher(tmp_path):
    _seed_teacher(tmp_path, "张三")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _reviewer_login(client, "review2026").status_code == 303
        csrf = _csrf(client)
        response = client.request(
            "DELETE",
            "/api/teachers/张三",
            json={"confirm": "张三"},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 403
        assert "无权" in response.json()["detail"]
        assert (tmp_path / "data" / "张三").is_dir()


def test_admin_can_delete_teacher_with_csrf(tmp_path):
    _seed_teacher(tmp_path, "张三")
    versions = ReportVersionStore(tmp_path / "runtime" / "reports" / "versions.db")
    versions.save("张三", "# 报告\n\n内容\n", author="editor")
    store = auth.AuthStore(tmp_path / "runtime" / "auth" / "auth.db")
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "alice", PASSWORD).status_code == 303
        # 缺少 CSRF 时中间件直接拒绝
        denied = client.request(
            "DELETE", "/api/teachers/张三", json={"confirm": "张三"}
        )
        assert denied.status_code == 403

        csrf = _csrf(client)
        response = client.request(
            "DELETE",
            "/api/teachers/张三",
            json={"confirm": "张三"},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert not (tmp_path / "data" / "张三").exists()
        assert versions.list("张三") == []
