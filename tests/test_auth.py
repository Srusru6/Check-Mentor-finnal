"""登录、会话、TOTP、锁定与访问控制测试；不调用真实模型。"""
import io
import json
import re
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from core import auth, webapp  # noqa: E402

LOGIN_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
META_CSRF_RE = re.compile(r'name="csrf-token" content="([^"]*)"')
PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def _fast_auth_env(monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "session")
    monkeypatch.setenv("CHECK_MENTOR_SECURE_COOKIES", "0")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("CHECK_MENTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_ALLOW_API_TOKEN", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REQUIRE_HTTPS", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_USER", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REVIEWER_PASSWORD", raising=False)
    monkeypatch.delenv("CHECK_MENTOR_REVIEWER_USERNAME", raising=False)
    # 测试用低成本 scrypt 参数，生产默认仍为 2**15
    monkeypatch.setattr(auth, "PASSWORD_N", 2**12)
    monkeypatch.setattr(auth, "PASSWORD_R", 8)
    monkeypatch.setattr(auth, "PASSWORD_P", 1)


def _store(root: Path) -> auth.AuthStore:
    return auth.AuthStore(root / "runtime" / "auth" / "auth.db")


def _login(client: TestClient, username: str, password: str, totp: str = "", next_url: str = "/"):
    page = client.get("/login")
    assert page.status_code == 200
    match = LOGIN_CSRF_RE.search(page.text)
    assert match, page.text
    return client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "totp": totp,
            "csrf_token": match.group(1),
            "next": next_url,
        },
        follow_redirects=False,
    )


def _session_csrf(client: TestClient) -> str:
    page = client.get("/")
    assert page.status_code == 200
    match = META_CSRF_RE.search(page.text)
    assert match
    return match.group(1)


def _seed_review_teacher(root: Path, teacher: str = "张三") -> None:
    data_root = root / "data" / teacher
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "p1.md": {
                    "title": "Paper One",
                    "doi": "10.1234/p1",
                    "publish_date": "2025-01",
                    "venue": "Nature",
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


def _reviewer_login(client: TestClient, password: str, next_url: str = "/"):
    page = client.get("/login")
    assert page.status_code == 200
    match = LOGIN_CSRF_RE.search(page.text)
    assert match, page.text
    return client.post(
        "/login",
        data={
            "login_as": "reviewer",
            "password": password,
            "csrf_token": match.group(1),
            "next": next_url,
        },
        follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# 基础密码 / TOTP 工具
# ---------------------------------------------------------------------------


def test_password_hash_is_salted_and_verifiable():
    encoded_a = auth.hash_password(PASSWORD)
    encoded_b = auth.hash_password(PASSWORD)
    assert encoded_a != encoded_b
    assert PASSWORD not in encoded_a
    assert auth.verify_password(PASSWORD, encoded_a)
    assert not auth.verify_password("wrong password", encoded_a)
    assert not auth.needs_rehash(encoded_a)


def test_totp_roundtrip_and_replay_step():
    secret = auth.generate_totp_secret()
    step = int(time.time() // 30)
    code = auth._totp_code(secret, step)
    assert auth.TOTP_RE.fullmatch(code)
    assert auth.verify_totp(secret, code) == step
    assert auth.verify_totp(secret, "000000") is None
    assert "otpauth://totp/" in auth.otpauth_uri("alice", secret)


def test_safe_next_blocks_open_redirects():
    assert webapp._safe_next("/report/x") == "/report/x"
    assert webapp._safe_next("https://evil.example") == "/"
    assert webapp._safe_next("//evil.example") == "/"
    assert webapp._safe_next("/\\evil.example") == "/"


# ---------------------------------------------------------------------------
# 登录与路由保护
# ---------------------------------------------------------------------------


def test_anonymous_is_redirected_or_rejected(tmp_path):
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

        page = client.get("/", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"].startswith("/login?next=")

        api = client.get("/api/teachers")
        assert api.status_code == 401
        assert api.json()["detail"] == "需要登录"

        login = client.get("/login")
        assert login.status_code == 200
        assert "登录以继续" in login.text
        assert "尚无登录账号" not in login.text  # 尚未创建用户时也使用通用提示
        assert "python -m core.auth" in login.text


def test_login_page_keeps_origin_header_usable(tmp_path):
    """Chromium 会把 Referrer-Policy: no-referrer 页面的同源表单 POST 的 Origin
    序列化为 ``null``，导致登录被 CSRF 校验拦下；必须保持 same-origin。"""
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        login = client.get("/login")
        assert login.headers["referrer-policy"] == "same-origin"
        assert 'name="referrer" content="same-origin"' in login.text


def test_login_success_access_csrf_and_logout(tmp_path):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = _login(client, "alice", PASSWORD)
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        cookie_header = response.headers.get("set-cookie", "")
        assert "cm_session=" in cookie_header
        assert "HttpOnly" in cookie_header
        assert "SameSite=lax" in cookie_header
        assert "Path=/" in cookie_header
        assert "Secure" not in cookie_header  # 显式测试 HTTP 场景

        index = client.get("/")
        assert index.status_code == 200
        assert "alice" in index.text
        assert "退出登录" in index.text
        csrf = _session_csrf(client)
        assert csrf

        assert client.get("/api/teachers").status_code == 200

        # 写操作缺少 CSRF 请求头 -> 403
        denied = client.post("/api/teachers/张三/generate")
        assert denied.status_code == 403

        allowed = client.post(
            "/api/teachers/张三/generate", headers={"X-CSRF-Token": csrf}
        )
        assert allowed.status_code == 404  # 通过 CSRF 后因数据不存在返回 404

        logout = client.post(
            "/logout", data={"csrf_token": csrf}, follow_redirects=False
        )
        assert logout.status_code == 303
        assert logout.headers["location"] == "/login"
        assert client.get("/", follow_redirects=False).status_code == 303
        assert client.get("/api/teachers").status_code == 401


def test_login_rejects_wrong_password_and_csrf(tmp_path):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        missing_csrf = client.post(
            "/login", data={"username": "alice", "password": PASSWORD}
        )
        assert missing_csrf.status_code == 403

        wrong = _login(client, "alice", "not-the-password")
        assert wrong.status_code == 401
        assert "用户名、密码或验证码错误" in wrong.text

        page = client.get("/login")
        token = LOGIN_CSRF_RE.search(page.text).group(1)
        bad_origin = client.post(
            "/login",
            data={
                "username": "alice",
                "password": PASSWORD,
                "csrf_token": token,
                "next": "/",
            },
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert bad_origin.status_code == 403

        # 沙箱 iframe 等不透明来源会发送 Origin: null，不能当作“无 Origin”放行
        null_origin = client.post(
            "/login",
            data={
                "username": "alice",
                "password": PASSWORD,
                "csrf_token": token,
                "next": "/",
            },
            headers={"Origin": "null"},
            follow_redirects=False,
        )
        assert null_origin.status_code == 403

        safe = _login(client, "alice", PASSWORD, next_url="https://evil.example")
        assert safe.status_code == 303
        assert safe.headers["location"] == "/"


def test_login_messages_do_not_enumerate_users(tmp_path):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        known = _login(client, "alice", "wrong-password")
        unknown = _login(client, "nobody", "wrong-password")
        assert known.status_code == unknown.status_code == 401
        assert "用户名、密码或验证码错误" in known.text
        assert "用户名、密码或验证码错误" in unknown.text


def test_protected_pages_require_login(tmp_path):
    output = tmp_path / "output"
    output.mkdir(parents=True)
    (output / "张三_final_report.md").write_text("# 报告\n", encoding="utf-8")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        for path in ("/report/张三", "/dashboard/张三", "/review/张三"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login")


# ---------------------------------------------------------------------------
# 锁定、TOTP、会话过期、禁用
# ---------------------------------------------------------------------------


def test_account_lockout_and_unlock(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_LOGIN_MAX_FAILS", "3")
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        for _ in range(3):
            assert _login(client, "alice", "wrong").status_code == 401

        # 密码正确也会因锁定被拒绝，且不暴露“已锁定”细节
        locked = _login(client, "alice", PASSWORD)
        assert locked.status_code == 401
        assert "用户名、密码或验证码错误" in locked.text

        store.unlock("alice")
        assert _login(client, "alice", PASSWORD).status_code == 303


def test_ip_rate_limit_blocks_more_login_attempts(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_LOGIN_IP_MAX_FAILS", "3")
    store = _store(tmp_path)
    for index in range(3):
        result = store.authenticate(f"nobody{index}", "wrong", ip="203.0.113.9")
        assert result.ok is False
        assert result.error == "invalid"
    blocked = store.authenticate("nobody", "wrong", ip="203.0.113.9")
    assert blocked.ok is False
    assert blocked.error == "rate_limited"
    assert blocked.retry_after > 0


def test_totp_is_required_and_replay_rejected(tmp_path):
    secret = auth.generate_totp_secret()
    step = int(time.time() // 30)
    code = auth._totp_code(secret, step)
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD, totp_secret=secret, last_totp_step=step - 10)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        missing = _login(client, "alice", PASSWORD)
        assert missing.status_code == 401

        success = _login(client, "alice", PASSWORD, totp=code)
        assert success.status_code == 303

        # 同一时间步的验证码不能重放（新客户端，避免沿用已登录会话）
    with TestClient(app) as second:
        replay = _login(second, "alice", PASSWORD, totp=code)
        assert replay.status_code == 401


def test_disabled_user_cannot_login(tmp_path):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    store.set_disabled("alice", True)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        response = _login(client, "alice", PASSWORD)
        assert response.status_code == 401
        assert "用户名、密码或验证码错误" in response.text


def test_session_idle_timeout(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "alice", PASSWORD).status_code == 303
        assert client.get("/").status_code == 200

        future = time.time() + 31 * 60
        monkeypatch.setattr(auth, "_now", lambda: future)
        assert client.get("/", follow_redirects=False).status_code == 303


# ---------------------------------------------------------------------------
# Token 模式与引导
# ---------------------------------------------------------------------------


def test_token_mode_is_fail_closed_without_token(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "token")
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/teachers").status_code == 503
        assert client.get("/healthz").status_code == 200


def test_token_mode_accepts_bearer_and_query(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_AUTH_MODE", "token")
    monkeypatch.setenv("CHECK_MENTOR_API_TOKEN", "s3cret")
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/teachers").status_code == 401
        assert (
            client.get(
                "/api/teachers", headers={"Authorization": "Bearer s3cret"}
            ).status_code
            == 200
        )
        assert client.get("/api/teachers?token=s3cret").status_code == 200


def test_session_mode_optional_api_token(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_ALLOW_API_TOKEN", "1")
    monkeypatch.setenv("CHECK_MENTOR_API_TOKEN", "machine-token")
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/teachers").status_code == 401
        assert (
            client.get(
                "/api/teachers", headers={"Authorization": "Bearer machine-token"}
            ).status_code
            == 200
        )
        # 静态 Token 不能访问 HTML 页面
        assert client.get("/", headers={"Authorization": "Bearer machine-token"}, follow_redirects=False).status_code == 303


def test_bootstrap_admin_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_BOOTSTRAP_USER", "admin")
    monkeypatch.setenv("CHECK_MENTOR_BOOTSTRAP_PASSWORD", PASSWORD)
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        assert _login(client, "admin", PASSWORD).status_code == 303
    store = _store(tmp_path)
    row = store._user_row("admin")
    assert row is not None
    assert PASSWORD not in row["password_hash"]


# ---------------------------------------------------------------------------
# 审计与 CLI
# ---------------------------------------------------------------------------


def test_audit_log_records_events_without_secrets(tmp_path):
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD)
    app = webapp.create_app(tmp_path)
    with TestClient(app) as client:
        _login(client, "alice", "wrong")
        _login(client, "alice", PASSWORD)
    text = store.audit_path.read_text(encoding="utf-8")
    assert '"event": "login_failed"' in text
    assert '"event": "login_success"' in text
    assert PASSWORD not in text
    assert "wrong" not in text


def test_cli_user_management(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASSWORD + "\n"))
    assert auth.main(["--workspace", str(tmp_path), "add-user", "bob", "--admin", "--password-stdin"]) == 0
    output = capsys.readouterr().out
    assert "已创建用户 bob" in output
    assert _store(tmp_path).user_exists("bob")

    monkeypatch.setattr(sys, "stdin", io.StringIO("new password value 123\n"))
    assert auth.main(["--workspace", str(tmp_path), "set-password", "bob", "--password-stdin"]) == 0
    store = _store(tmp_path)
    assert store.authenticate("bob", "new password value 123").ok

    assert auth.main(["--workspace", str(tmp_path), "list-users"]) == 0
    assert "bob" in capsys.readouterr().out

    assert auth.main(["--workspace", str(tmp_path), "disable", "bob"]) == 0
    assert store.authenticate("bob", "new password value 123").ok is False

    assert auth.main(["--workspace", str(tmp_path), "enable", "bob"]) == 0
    assert store.authenticate("bob", "new password value 123").ok

    assert auth.main(["--workspace", str(tmp_path), "delete", "bob", "--yes"]) == 0
    assert not store.user_exists("bob")


# ---------------------------------------------------------------------------
# 共享审核账号
# ---------------------------------------------------------------------------


def test_reviewer_shared_password_restrictions_and_comments(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_REVIEWER_PASSWORD", "review2026")
    _seed_review_teacher(tmp_path, "张三")
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        login_page = client.get("/login")
        assert "审核人员登录（统一密码）" in login_page.text
        assert "审核账号只能查看报告" in login_page.text

        # 普通登录框不能使用共享审核账号
        normal = _login(client, "reviewer", "review2026")
        assert normal.status_code == 401
        assert "用户名、密码或验证码错误" in normal.text

        wrong = _reviewer_login(client, "wrong-password")
        assert wrong.status_code == 401
        assert "审核密码错误" in wrong.text

        success = _reviewer_login(client, "review2026")
        assert success.status_code == 303
        assert success.headers["location"] == "/"

        index = client.get("/")
        assert index.status_code == 200
        assert 'data-reviewer="1"' in index.text
        assert 'href="/review"' in index.text
        assert 'href="/upload"' not in index.text
        assert "已登录：<b>reviewer</b>（只读审核员）" in index.text

        assert client.get("/review").status_code == 200
        assert client.get("/upload").status_code == 403
        assert client.get("/api/teachers").status_code == 200
        csrf = _session_csrf(client)
        # 审核员不能上传、生成或查看任务队列
        assert client.post(
            "/api/analyze", headers={"X-CSRF-Token": csrf}
        ).status_code == 403
        assert client.get("/api/jobs").status_code == 403
        assert client.get("/api/queue").status_code == 403
        assert client.post(
            "/api/teachers/张三/generate", headers={"X-CSRF-Token": csrf}
        ).status_code == 403
        assert client.post(
            "/api/teachers/张三/status",
            json={"approved": True},
            headers={"X-CSRF-Token": csrf},
        ).status_code == 403

        review = client.get("/review/张三")
        assert review.status_code == 200
        assert 'data-reviewer="1"' in review.text
        assert "审核意见（0）" in review.text
        assert "阅读模式" in review.text
        assert "编辑报告" not in review.text
        assert client.get("/report/张三/edit").status_code == 403
        assert client.get("/report/张三/versions").status_code == 403
        assert client.get("/api/reports/张三/versions").status_code == 403
        assert client.get("/admin/users").status_code == 403
        assert client.get("/api/admin/users").status_code == 403
        assert client.get("/admin/activity").status_code == 403

        # 允许下载 Markdown
        assert client.get("/report/张三/download").status_code == 200

        created = client.post(
            "/api/reviews/张三/comments",
            json={"author": "王老师", "comment": "建议补充本科生项目说明。"},
            headers={"X-CSRF-Token": csrf},
        )
        assert created.status_code == 201
        comment = created.json()
        assert comment["author"] == "王老师"
        assert comment["body"] == "建议补充本科生项目说明。"

        review2 = client.get("/review/张三")
        assert "建议补充本科生项目说明。" in review2.text
        assert "王老师" in review2.text
        assert "审核意见（1）" in review2.text

    # 管理员也能看到同一条审核意见
    with TestClient(app) as admin:
        assert _login(admin, "alice", PASSWORD).status_code == 303
        review = admin.get("/review/张三")
        assert review.status_code == 200
        assert "建议补充本科生项目说明。" in review.text


def test_editor_account_can_open_editor_but_not_admin(tmp_path):
    _seed_review_teacher(tmp_path, "张三")
    store = _store(tmp_path)
    store.create_user(
        "editor1", "long-enough-password", can_edit=True
    )
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "editor1", "long-enough-password").status_code == 303
        page = client.get("/report/张三/edit")
        assert page.status_code == 200
        assert "保存新版本" in page.text
        assert client.get("/admin/users").status_code == 403
        assert client.get("/api/admin/users").status_code == 403
        assert client.get("/admin/activity").status_code == 403
        assert client.get("/upload").status_code == 403
        assert client.get("/api/analyze", headers={"X-CSRF-Token": ""}).status_code in (403, 405)

        csrf = _session_csrf(client)
        assert client.post(
            "/api/analyze", headers={"X-CSRF-Token": csrf}
        ).status_code == 403
        saved = client.post(
            "/api/reports/张三/versions",
            json={
                "content": "# 新报告\n\n## 一、核心研究贡献\n\n编辑后的正文。\n",
                "message": "编辑测试",
                "base_version": 1,
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert saved.status_code == 201
        assert saved.json()["author"] == "editor1"


def test_editor_account_can_edit_flag_persists(tmp_path):
    store = _store(tmp_path)
    user = store.create_user(
        "editor1", "long-enough-password", can_edit=True
    )
    assert user.can_edit is True
    assert user.review_only is False

    result = store.authenticate("editor1", "long-enough-password")
    assert result.ok is True
    assert result.user is not None and result.user.can_edit is True

    token = store.create_session(result.user)
    session = store.get_session(token)
    assert session is not None and session.user.can_edit is True
    users = store.list_users()
    item = next(item for item in users if item["username"] == "editor1")
    assert item["can_edit"] is True


def test_reviewer_account_sync_updates_password_and_rejects_short(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.ensure_reviewer_account("reviewer", "12345")

    user = store.ensure_reviewer_account("reviewer", "review2026")
    assert user.review_only is True
    assert store.authenticate_reviewer("review2026").ok is True
    assert store.authenticate("reviewer", "review2026").ok is False

    old_session = store.create_session(user)
    assert store.get_session(old_session).user.review_only is True

    # 修改共享密码会撤销旧会话
    store.ensure_reviewer_account("reviewer", "new-review-pass")
    assert store.get_session(old_session) is None
    assert store.authenticate_reviewer("review2026").ok is False
    assert store.authenticate_reviewer("new-review-pass").ok is True


def test_reviewer_login_hidden_when_account_provisioning_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CHECK_MENTOR_REVIEWER_PASSWORD", "review2026")
    store = _store(tmp_path)
    store.create_user("reviewer", PASSWORD, role="admin")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        page = client.get("/login")
        assert "审核人员登录" not in page.text
        assert _reviewer_login(client, "review2026").status_code == 404


def test_teacher_status_only_admin_can_change(tmp_path):
    _seed_review_teacher(tmp_path, "张三")
    store = _store(tmp_path)
    store.create_user("alice", PASSWORD, role="admin")
    store.create_user("bob", PASSWORD, role="user")
    app = webapp.create_app(tmp_path)

    with TestClient(app) as client:
        assert _login(client, "bob", PASSWORD).status_code == 303
        csrf = _session_csrf(client)

        # 普通用户只能查看，不能修改
        listing = client.get("/api/teachers").json()["teachers"]
        assert listing[0]["approved"] is False
        denied = client.post(
            "/api/teachers/张三/status",
            json={"approved": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert denied.status_code == 403
        assert (
            client.get("/api/teachers").json()["teachers"][0]["approved"]
            is False
        )

        # 管理员可以修改，并记录操作人
        client.cookies.clear()
        assert _login(client, "alice", PASSWORD).status_code == 303
        csrf = _session_csrf(client)
        updated = client.post(
            "/api/teachers/张三/status",
            json={"approved": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert updated.status_code == 200
        assert updated.json()["approved"] is True
        assert updated.json()["updated_by"] == "alice"
        assert (
            client.get("/api/teachers").json()["teachers"][0]["approved"]
            is True
        )
        page = client.get("/review")
        assert "<th>状态</th>" in page.text
        assert 'data-admin="1"' in page.text

        # 重启/重新创建应用后状态仍然保留
        reopened = webapp.create_app(tmp_path)
        with TestClient(reopened) as fresh:
            assert _login(fresh, "alice", PASSWORD).status_code == 303
            assert (
                fresh.get("/api/teachers").json()["teachers"][0]["approved"]
                is True
            )
