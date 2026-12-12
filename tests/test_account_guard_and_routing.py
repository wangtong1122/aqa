"""托管账号防污染护栏、苍穹思考模式兼容、账号健康预检、运行上限放开与视觉路由单测。"""

from __future__ import annotations

import inspect
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from aqa.agent.tools import unified_context_tools
from aqa.config import (
    Account,
    AuthConfig,
    EnvironmentConfig,
    ModelsConfig,
    ProjectConfig,
    RepoConfig,
    RuntimeSettings,
    load_models,
)
from aqa.execution import run_pytest
from aqa.exploration import BrowserExplorerSession
from aqa.runtime.auth import (
    MANAGED_ACCOUNT_MUTATION_REASON,
    ApiSession,
    AuthManager,
    _plan_login_with_llm,
    check_managed_account_mutation,
)
from aqa.secrets import encrypt_value, generate_master_key


def _make_project(
    tmp_path: Path,
    *,
    base_url: str = "http://127.0.0.1:18080",
    accounts: list[Account] | None = None,
    auth: AuthConfig | None = None,
) -> ProjectConfig:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    return ProjectConfig(
        id="juice-guard",
        code="JUICE",
        name="Juice Guard Demo",
        repos=[RepoConfig(name="demo", path=repo)],
        environment=EnvironmentConfig(
            base_urls={"api": base_url, "web": base_url},
            allowed_hosts=["127.0.0.1"],
            timeout_s=5.0,
        ),
        auth=auth or AuthConfig(strategy="static_token"),
        accounts=accounts or [],
    )


def _alice_account() -> Account:
    return Account(
        alias="customer_alice",
        role="CUSTOMER",
        attributes={"email": "alice@example.com", "phone": "13800001111"},
        credentials={
            "email": encrypt_value("alice@example.com"),
            "username": encrypt_value("alice_managed"),
            "password": encrypt_value("SuperSecret!123"),
            "token": encrypt_value("tok-alice-static-999"),
        },
    )


# ---------------------------------------------------------------- 1. 托管账号防污染护栏


def test_check_managed_account_mutation_blocks_destructive_and_allows_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.delenv("AQA_ALLOW_MANAGED_CRED_MUTATION", raising=False)
    proj = _make_project(tmp_path, accounts=[_alice_account()])

    # 1) 拦截 Juice Shop GET 改密接口（托管账号 actor）
    r_get_cp = check_managed_account_mutation(
        proj,
        "customer_alice",
        "GET",
        "http://127.0.0.1:18080/rest/user/change-password?current=old&new=New123!&repeat=New123!",
    )
    assert r_get_cp == MANAGED_ACCOUNT_MUTATION_REASON
    assert "alice@example.com" not in r_get_cp
    assert "SuperSecret!123" not in r_get_cp

    # 2) 拦截 POST /rest/user/reset-password（托管账号 actor 或匿名但 body 命中托管账号 email/username）
    assert (
        check_managed_account_mutation(
            proj,
            "customer_alice",
            "POST",
            "http://127.0.0.1:18080/rest/user/reset-password",
            {"email": "other@example.com", "answer": "a", "new": "x", "repeat": "x"},
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )
    assert (
        check_managed_account_mutation(
            proj,
            None,
            "POST",
            "http://127.0.0.1:18080/rest/user/reset-password",
            {"email": "alice@example.com", "answer": "a", "new": "x", "repeat": "x"},
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )
    assert (
        check_managed_account_mutation(
            proj,
            None,
            "POST",
            "http://127.0.0.1:18080/rest/user/reset-password",
            json.dumps({"username": "alice_managed", "new": "x"}).encode("utf-8"),
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )

    # 3) 拦截 POST /dataerasure（JSON 与 form-urlencoded）
    assert (
        check_managed_account_mutation(
            proj,
            "customer_alice",
            "POST",
            "http://127.0.0.1:18080/dataerasure",
            {"email": "alice@example.com"},
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )
    assert (
        check_managed_account_mutation(
            proj,
            None,
            "POST",
            "http://127.0.0.1:18080/dataerasure",
            "email=alice%40example.com&securityAnswer=test",
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )

    # 4) 拦截 DELETE /api/Users/1 与 PUT/PATCH 敏感字段
    assert (
        check_managed_account_mutation(
            proj,
            "customer_alice",
            "DELETE",
            "http://127.0.0.1:18080/api/Users/1",
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )
    assert (
        check_managed_account_mutation(
            proj,
            "customer_alice",
            "PUT",
            "http://127.0.0.1:18080/api/Users/1",
            {"password": "new-password"},
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )
    assert (
        check_managed_account_mutation(
            proj,
            "customer_alice",
            "PATCH",
            "http://127.0.0.1:18080/api/Users/1",
            {"deluxeToken": "forged-token"},
        )
        == MANAGED_ACCOUNT_MUTATION_REASON
    )

    # 5) 放行托管账号的正常业务写操作与只读访问
    assert check_managed_account_mutation(
        proj, "customer_alice", "POST", "http://127.0.0.1:18080/api/BasketItems", {"ProductId": 1, "quantity": 1}
    ) is None
    assert check_managed_account_mutation(
        proj, "customer_alice", "POST", "http://127.0.0.1:18080/rest/basket/1/checkout", {"couponData": ""}
    ) is None
    assert check_managed_account_mutation(
        proj, "customer_alice", "PUT", "http://127.0.0.1:18080/api/BasketItems/1", {"quantity": 2}
    ) is None
    assert check_managed_account_mutation(
        proj, "customer_alice", "GET", "http://127.0.0.1:18080/rest/user/change-password"
    ) is None
    assert check_managed_account_mutation(
        proj, "customer_alice", "GET", "http://127.0.0.1:18080/api/Users/1"
    ) is None
    assert check_managed_account_mutation(
        proj, "customer_alice", "POST", "http://127.0.0.1:18080/api/Users", {"email": "aqa-test-new@example.com"}
    ) is None

    # 6) 放行临时 [AQA-TEST] 账号（actor_alias=None 或未登记别名）的改密/重置/注销测试
    assert check_managed_account_mutation(
        proj,
        None,
        "GET",
        "http://127.0.0.1:18080/rest/user/change-password?current=old&new=New123!&repeat=New123!",
    ) is None
    assert check_managed_account_mutation(
        proj,
        None,
        "POST",
        "http://127.0.0.1:18080/rest/user/reset-password",
        {"email": "aqa-test-ephemeral@example.com", "answer": "a", "new": "x", "repeat": "x"},
    ) is None
    assert check_managed_account_mutation(
        proj,
        None,
        "POST",
        "http://127.0.0.1:18080/dataerasure",
        {"email": "aqa-test-ephemeral@example.com"},
    ) is None
    assert check_managed_account_mutation(
        proj,
        "ephemeral_aqa_user",
        "DELETE",
        "http://127.0.0.1:18080/api/Users/999",
    ) is None

    # 7) 仅在 AQA_ALLOW_MANAGED_CRED_MUTATION=1 时放行
    monkeypatch.setenv("AQA_ALLOW_MANAGED_CRED_MUTATION", "1")
    assert check_managed_account_mutation(
        proj,
        "customer_alice",
        "GET",
        "http://127.0.0.1:18080/rest/user/change-password?current=old&new=New123!&repeat=New123!",
    ) is None


async def test_probe_api_and_plugin_enforce_managed_account_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = generate_master_key()
    monkeypatch.setenv("AQA_SECRET_KEY", key)
    monkeypatch.delenv("AQA_ALLOW_MANAGED_CRED_MUTATION", raising=False)

    hits: list[tuple[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _ok(self) -> None:
            hits.append((self.command, self.path))
            raw = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._ok()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._ok()

        def do_DELETE(self) -> None:
            self._ok()

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        # 1) probe_api 拦截托管账号改密（params 传参）与重置（匿名命中邮箱），绝不发包到后端
        proj = _make_project(tmp_path, base_url=base_url, accounts=[_alice_account()])
        workdir = tmp_path / "work"
        workdir.mkdir()
        tools = {t.name: t.handler for t in unified_context_tools(project=proj, workdir=workdir)}

        blocked_cp = await tools["probe_api"](
            {
                "method": "GET",
                "path": "/rest/user/change-password",
                "actor": "customer_alice",
                "params": {"current": "old", "new": "new1", "repeat": "new1"},
            }
        )
        assert blocked_cp.get("is_error") is True
        assert "托管账号防污染护栏" in blocked_cp["content"][0]["text"]

        blocked_reset = await tools["probe_api"](
            {
                "method": "POST",
                "path": "/rest/user/reset-password",
                "json_body": {"email": "alice@example.com", "new": "x", "repeat": "x"},
            }
        )
        assert blocked_reset.get("is_error") is True
        assert "托管账号防污染护栏" in blocked_reset["content"][0]["text"]
        assert hits == []

        # 放行正常业务请求与临时账号重置
        ok_basket = await tools["probe_api"](
            {"method": "POST", "path": "/api/BasketItems", "actor": "customer_alice", "json_body": {"ProductId": 1}}
        )
        assert not ok_basket.get("is_error")
        ok_ephemeral = await tools["probe_api"](
            {
                "method": "POST",
                "path": "/rest/user/reset-password",
                "json_body": {"email": "aqa-test-001@example.com", "new": "x", "repeat": "x"},
            }
        )
        assert not ok_ephemeral.get("is_error")
        assert len(hits) == 2

        # 2) pytest plugin api 夹具按调用捕获 alias 并抛 PermissionError
        monkeypatch.setenv("AQA_HOME", str(tmp_path))
        monkeypatch.setenv("AQA_CONFIG_DIR", str(tmp_path / "config"))
        monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
        proj_dir = tmp_path / "config" / "projects" / "juice-guard"
        proj_dir.mkdir(parents=True)
        proj_yaml = {
            "id": "juice-guard",
            "code": "JUICE",
            "name": "Juice Guard",
            "repos": [{"name": "demo", "path": str(tmp_path / "repo")}],
            "environment": {"base_urls": {"api": base_url, "web": base_url}},
            "auth": {"strategy": "static_token"},
            "accounts": [
                {
                    "alias": "customer_alice",
                    "role": "CUSTOMER",
                    "attributes": {"email": "alice@example.com"},
                    "credentials": {"token": encrypt_value("tok-alice-static-999")},
                }
            ],
        }
        (proj_dir / "project.yaml").write_text(yaml.safe_dump(proj_yaml, allow_unicode=True), encoding="utf-8")

        script = tmp_path / "test_plugin_guard.py"
        script.write_text(
            """
import pytest
TEST_POINT_ID = "TP-JUICE-0001"

def test_api_fixture_guard(api):
    c_alice = api("customer_alice")
    c_anon = api()
    with pytest.raises(PermissionError, match="托管账号防污染护栏"):
        c_alice.get("/rest/user/change-password?current=old&new=n&repeat=n")
    with pytest.raises(PermissionError, match="托管账号防污染护栏"):
        c_alice.delete("/api/Users/1")
    with pytest.raises(PermissionError, match="托管账号防污染护栏"):
        c_anon.post("/rest/user/reset-password", json={"email": "alice@example.com", "new": "x"})
    r_ok = c_alice.post("/api/BasketItems", json={"ProductId": 1})
    assert r_ok.status_code == 200
    r_eph = c_anon.get("/rest/user/change-password?current=old&new=n&repeat=n")
    assert r_eph.status_code == 200
""",
            encoding="utf-8",
        )
        run = run_pytest("juice-guard", [script], kind="script_trial")
        assert run.exit_code == 0, run.outcomes
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- 2. 苍穹思考兼容与账号健康预检


def test_plan_login_with_llm_strips_think_block_and_uses_2048_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "models.yaml").write_text(
        "providers:\n  p:\n    type: openai\nmodels:\n  cq-think:\n    provider: p\n    protocol: openai_chat\n"
        "    upstream_url: http://127.0.0.1:9/v1/chat/completions\n    upstream_model: m\nroutes:\n  ai_login: cq-think\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    load_models.cache_clear()
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)

    captured_payloads: list[dict[str, Any]] = []

    class _FakeThinkProxy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_payloads.append(payload)
            reply_text = (
                "<think>先看控件 [0] 和 [1]，其中 [0] 是邮箱输入框，[1] 是密码框，[2] 是登录按钮。</think>\n"
                '[{"action": "fill", "idx": 0, "cred_key": "email"}, {"action": "click", "idx": 2}]'
            )
            resp = {"content": [{"type": "text", "text": reply_text}]}
            raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _FakeThinkProxy)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AQA_PROXY_URL", f"http://127.0.0.1:{port}")

    try:
        plan = _plan_login_with_llm(
            {"url": "http://127.0.0.1/login", "title": "Login", "elements": [{"idx": 0, "tag": "input"}]},
            ["email", "password"],
            "",
            "demo",
        )
        assert plan == [{"action": "fill", "idx": 0, "cred_key": "email"}, {"action": "click", "idx": 2}]
        assert len(captured_payloads) == 1
        assert captured_payloads[0]["max_tokens"] == 2048
    finally:
        srv.shutdown()
        load_models.cache_clear()


def test_verify_actor_health_ok_empty_and_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    ok_acc = Account(alias="healthy_user", role="USER", credentials={"token": encrypt_value("tok-healthy-123")})
    broken_acc = Account(alias="broken_user", role="USER", credentials={})
    proj = _make_project(tmp_path, accounts=[ok_acc, broken_acc])
    mgr = AuthManager(proj)

    res_ok = mgr.verify_actor_health("healthy_user")
    assert res_ok == {"alias": "healthy_user", "ok": True, "error": ""}

    res_broken = mgr.verify_actor_health("broken_user")
    assert res_broken["alias"] == "broken_user"
    assert res_broken["ok"] is False
    assert res_broken["error"]

    # 无 header 且无 cookie 时应返回 ok=False
    monkeypatch.setattr(mgr, "api_session", lambda _alias: ApiSession(headers={}, cookies={}))
    res_empty = mgr.verify_actor_health("healthy_user")
    assert res_empty["ok"] is False
    assert "未获取到有效" in res_empty["error"]


# ---------------------------------------------------------------- 3. 运行上限、探索预算与视觉路由


def test_lifted_runtime_settings_and_exploration_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in (
        "AQA_MAX_TURNS_RULE_EXTRACTION",
        "AQA_MAX_TURNS_W0",
        "AQA_MAX_TURNS_CASE_DESIGN",
        "AQA_MAX_TURNS_W1",
        "AQA_MAX_TURNS_CASE_REVIEW",
        "AQA_MAX_TURNS_W15",
        "AQA_MAX_TURNS_SCRIPT_GENERATION",
        "AQA_MAX_TURNS_W2",
        "AQA_MAX_TURNS_FAILURE_TRIAGE",
        "AQA_MAX_TURNS_W3",
        "AQA_MAX_TURNS_EXPLORATION",
        "AQA_MAX_TURNS_W4",
        "AQA_SCRIPT_MAX_ROUNDS",
        "AQA_W2_MAX_ROUNDS",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = RuntimeSettings()
    assert settings.max_turns_rule_extraction == 240
    assert settings.max_turns_case_design == 260
    assert settings.max_turns_case_review == 200
    assert settings.max_turns_script_generation == 220
    assert settings.max_turns_failure_triage == 180
    assert settings.max_turns_exploration == 320
    assert settings.script_max_rounds == 8

    # BrowserExplorerSession 放开默认上限
    proj = _make_project(tmp_path)
    sess = BrowserExplorerSession(proj, "web", tmp_path / "shots")
    assert sess.max_steps == 50
    for idx in range(2100):
        sess._append_http_log({"idx": idx, "url": f"http://127.0.0.1/api/{idx}", "method": "GET"})
    assert len(sess.network_logs) == 2000
    assert len(sess.get_network_logs()) == 60
    assert len(sess.get_network_logs(limit=999)) == 500
    assert inspect.signature(sess.snapshot).parameters["element_limit"].default == 400


def test_explorer_route_handler_blocks_managed_account_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 BrowserExplorerSession._open_context 路由拦截托管账号改密并返回 403 JSON。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.delenv("AQA_ALLOW_MANAGED_CRED_MUTATION", raising=False)

    backend_hits: list[str] = []

    class _SiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/rest/user/change-password"):
                backend_hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"changed":true}')
                return
            html = "<!doctype html><html><head><title>App</title></head><body><h1>App</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

    srv = HTTPServer(("127.0.0.1", 0), _SiteHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    proj = _make_project(tmp_path, base_url=base, accounts=[_alice_account()])
    sess = BrowserExplorerSession(proj, "web", tmp_path / "exp_shots", allow_destructive=False)
    try:
        sess.start(actor="customer_alice", start_path="/")
        assert sess._page is not None
        res = sess._page.evaluate(
            """async () => {
                const r = await fetch('/rest/user/change-password?current=a&new=b&repeat=b');
                return { status: r.status, body: await r.json() };
            }"""
        )
        assert res["status"] == 403
        assert "托管账号防污染护栏" in res["body"]["error"]
        assert backend_hits == []

        # allow_destructive=False 时即使设了环境变量也仍应拦截
        monkeypatch.setenv("AQA_ALLOW_MANAGED_CRED_MUTATION", "1")
        res_still_blocked = sess._page.evaluate(
            """async () => {
                const r = await fetch('/rest/user/change-password?current=a&new=b&repeat=b');
                return { status: r.status, body: await r.json() };
            }"""
        )
        assert res_still_blocked["status"] == 403
        assert backend_hits == []
    finally:
        sess.close()
        srv.shutdown()


async def test_models_example_yaml_and_inspect_image_vision_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    example_path = repo_root / "config" / "models.example.yaml"
    cfg = ModelsConfig.model_validate(yaml.safe_load(example_path.read_text(encoding="utf-8")))

    assert cfg.routes["vision"] == "qwen3.8-flash"
    assert cfg.models["qwen3.8-flash"]["supports_vision"] is True
    for wf in (
        "default",
        "rule_extraction",
        "case_design",
        "case_review",
        "script_generation",
        "failure_triage",
        "exploration",
        "ai_login",
    ):
        alias = cfg.model_for(wf)
        assert cfg.models[alias]["provider"] == "cangqiong"
        assert alias in ("glm-5.2", "deepseek-v4-flash")

    # inspect_image 必须优先采用 routes.vision，即使前面还有别的 supports_vision=true 模型
    cfg_dir = tmp_path / "cfg_v"
    cfg_dir.mkdir()
    (cfg_dir / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"p": {"type": "openai"}},
                "models": {
                    "other-vlm": {
                        "provider": "p",
                        "protocol": "openai_chat",
                        "upstream_url": "http://127.0.0.1:9/v1/chat/completions",
                        "upstream_model": "other",
                        "supports_vision": True,
                    },
                    "qwen3.8-flash": {
                        "provider": "p",
                        "protocol": "openai_chat",
                        "upstream_url": "http://127.0.0.1:9/v1/chat/completions",
                        "upstream_model": "qwen3.8-flash",
                        "supports_vision": True,
                    },
                },
                "routes": {"default": "other-vlm", "vision": "qwen3.8-flash"},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    load_models.cache_clear()

    seen_models: list[str] = []

    class _FakeVisionProxy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_models.append(payload["model"])
            raw = json.dumps({"content": [{"type": "text", "text": "页面布局正常"}]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _FakeVisionProxy)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AQA_PROXY_URL", f"http://127.0.0.1:{port}")

    try:
        workdir = tmp_path / "vision_work"
        workdir.mkdir()
        img = workdir / "sample.png"
        Image.new("RGB", (64, 64), (200, 220, 240)).save(img, format="PNG")
        proj = _make_project(tmp_path)
        tools = {t.name: t.handler for t in unified_context_tools(project=proj, workdir=workdir)}
        res = await tools["inspect_image"]({"image_paths": ["sample.png"], "question": "检查页面"})
        assert not res.get("is_error"), res
        parsed = json.loads(res["content"][0]["text"])
        assert parsed["model"] == "qwen3.8-flash"
        assert seen_models == ["qwen3.8-flash"]
    finally:
        srv.shutdown()
        load_models.cache_clear()
