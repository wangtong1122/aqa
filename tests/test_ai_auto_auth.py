"""AI 自动看页面登录（ai_auto）端到端测试：零硬编码配置 + 凭证永不发给大模型 + Token/Cookie 自动捕获。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aqa.config import Account, AuthConfig, EnvironmentConfig, ProjectConfig
from aqa.db.seed import ensure_defaults
from aqa.runtime.auth import AuthManager
from aqa.secrets import encrypt_value, generate_master_key
from tests.helpers import seed_models

_TEST_MODE_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>全媒体登录</title></head>
<body>
  <div role="tablist">
    <button id="tab-pwd" role="tab" type="button" onclick="showTab('pwd')">密码登录</button>
    <button id="tab-test" role="tab" type="button" onclick="showTab('test')">测试模式</button>
  </div>
  <div id="panel-pwd">
    <input type="text" placeholder="请输入账号" id="u" />
    <input type="password" placeholder="请输入密码" id="p" />
    <button type="button" onclick="alert('wrong')">登录</button>
  </div>
  <div id="panel-test" style="display:none">
    <input type="tel" placeholder="请输入手机号" id="phone" />
    <button type="button" onclick="submitTest()">立即登录</button>
  </div>
  <script>
    function showTab(t) {
      document.getElementById('panel-pwd').style.display = t === 'pwd' ? 'block' : 'none';
      document.getElementById('panel-test').style.display = t === 'test' ? 'block' : 'none';
    }
    async function submitTest() {
      const phone = document.getElementById('phone').value;
      const r = await fetch('/api/test-login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ phone })
      });
      if (r.ok) {
        const d = await r.json();
        localStorage.setItem('access_token', d.data.token);
        location.href = '/home';
      }
    }
  </script>
</body>
</html>"""

_HOME_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>工作台</title></head>
<body>
  <h1>欢迎进入系统</h1>
  <script>
    const tok = localStorage.getItem('access_token') || '';
    if (tok) {
      fetch('/api/profile', { headers: { Authorization: 'Bearer ' + tok } });
    }
  </script>
</body>
</html>"""

_SMS_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>工作号登录</title></head>
<body>
  <form onsubmit="return false">
    <div><label for="mobile">手机号</label><input id="mobile" placeholder="请输入手机号" /></div>
    <div>
      <label for="sms">验证码</label>
      <input id="sms" placeholder="请输入短信验证码" />
      <button type="button" onclick="fetch('/api/send-sms', {method:'POST'})">获取验证码</button>
    </div>
    <div>
      <label><input id="agree" type="checkbox" /> 我已阅读并同意用户协议与隐私条款</label>
    </div>
    <button type="button" onclick="submitSms()">登录</button>
  </form>
  <script>
    async function submitSms() {
      if (!document.getElementById('agree').checked) return;
      const phone = document.getElementById('mobile').value;
      const code = document.getElementById('sms').value;
      const r = await fetch('/api/sms-login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ phone, code })
      });
      if (r.ok) {
        const d = await r.json();
        sessionStorage.setItem('jwt', d.data.token);
        location.href = '/dashboard';
      }
    }
  </script>
</body>
</html>"""

_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>看板</title></head><body><h1>看板</h1></body></html>"""

_ELEMENT_UI_SMS_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"><title>企管登录</title>
  <style>
    .el-checkbox { display: inline-flex; align-items: center; cursor: pointer; }
    .el-checkbox__input { position: relative; display: inline-flex; margin-right: 8px; }
    .el-checkbox__inner { display: inline-block; width: 14px; height: 14px; border: 1px solid #dcdfe6; }
    .el-checkbox__original { opacity: 0; width: 0; height: 0; position: absolute; margin: 0; z-index: -1; }
  </style>
</head>
<body>
  <form onsubmit="return false">
    <div><input id="el-mobile" placeholder="请输入手机号码" /></div>
    <div>
      <input id="el-sms" placeholder="请输入验证码" />
      <button type="button" onclick="fetch('/api/send-sms', {method:'POST'})">获取验证码</button>
    </div>
    <div>
      <label class="el-checkbox agree-checkbox">
        <span class="el-checkbox__input">
          <span class="el-checkbox__inner"></span>
          <input id="el-agree" type="checkbox" class="el-checkbox__original" />
        </span>
        <span class="el-checkbox__label">
          我已阅读并同意 《<span onclick="event.preventDefault(); event.stopPropagation();">企业工作号服务协议</span>》、《<span onclick="event.preventDefault(); event.stopPropagation();">企业工作号隐私政策</span>》
        </span>
      </label>
    </div>
    <button type="button" onclick="submitElSms()">登 录</button>
  </form>
  <script>
    const cb = document.getElementById('el-agree');
    const lbl = document.querySelector('.agree-checkbox');
    cb.addEventListener('change', () => {
      lbl.classList.toggle('is-checked', cb.checked);
    });
    async function submitElSms() {
      if (!cb.checked) return;
      const phone = document.getElementById('el-mobile').value;
      const code = document.getElementById('el-sms').value;
      const r = await fetch('/api/el-sms-login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ phone, code })
      });
      if (r.ok) {
        location.href = '/el-dashboard';
      }
    }
  </script>
</body>
</html>"""

_EL_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>工作台</title></head>
<body>
  <h1>企管工作台</h1>
  <script>
    fetch('/api/el-overview', { headers: { 'x-company-id': '855', 'x-team-id': '0', 'x-current-department': '0' } });
  </script>
</body>
</html>"""


@pytest.fixture
def mock_login_sites():
    state: dict[str, Any] = {"send_sms_clicked": False, "last_login_body": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            pages = {
                "/test-mode-login": _TEST_MODE_LOGIN_HTML,
                "/home": _HOME_HTML,
                "/sms-login": _SMS_LOGIN_HTML,
                "/dashboard": _DASHBOARD_HTML,
                "/el-sms-login": _ELEMENT_UI_SMS_LOGIN_HTML,
                "/el-dashboard": _EL_DASHBOARD_HTML,
            }
            if self.path in pages:
                body = pages[self.path].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/api/profile", "/api/el-overview"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/send-sms":
                state["send_sms_clicked"] = True
                self.send_response(200)
                self.end_headers()
                return
            if self.path == "/api/test-login" and body.get("phone") == "13800001111":
                state["last_login_body"] = body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "sid=tm-cookie; Path=/")
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "data": {"token": "tok-testmode-123"}}).encode("utf-8"))
                return
            if self.path == "/api/sms-login" and body.get("phone") == "13900000001" and body.get("code") == "123456":
                state["last_login_body"] = body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "work_sid=sms-cookie; Path=/")
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "data": {"token": "tok-sms-999"}}).encode("utf-8"))
                return
            if self.path == "/api/el-sms-login" and body.get("phone") == "13802885224" and body.get("code") == "992432":
                state["last_login_body"] = body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "company_token=el-cookie-855; Path=/")
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "success": True, "data": {"userInfo": {"id": 1}}}).encode("utf-8"))
                return
            self.send_response(401)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", state
    server.shutdown()


def _make_project(base_url: str, account: Account, options: dict[str, Any] | None = None) -> ProjectConfig:
    return ProjectConfig(
        id="demo-ai-auth",
        code="DEMO",
        name="演示项目",
        repos=[],
        environment=EnvironmentConfig(base_urls={"web": base_url, "api": base_url}),
        auth=AuthConfig(strategy="ai_auto", options=options or {}),
        accounts=[account],
    )


def test_ai_auto_test_mode_phone_only(mock_login_sites: tuple[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """全媒体风格：只需给手机号，AI 自动切到「测试模式」、填手机号、点登录并抓回 Token 与 Cookie。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    base_url, state = mock_login_sites
    acc = Account(
        alias="u_media",
        role="USER",
        credentials={"phone": encrypt_value("13800001111")},
    )
    proj = _make_project(f"{base_url}/test-mode-login", acc, options={"disable_llm_plan": True})
    sess = AuthManager(proj).api_session("u_media")
    assert sess.headers.get("Authorization") == "Bearer tok-testmode-123"
    assert sess.cookies.get("sid") == "tm-cookie"
    assert state["last_login_body"] == {"phone": "13800001111"}


def test_ai_auto_phone_sms_with_checkbox_and_ignore_send_btn(
    mock_login_sites: tuple[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """工作号/智慧审计风格：只需给手机号+固定验证码，自动勾选协议、不点发送验证码、自动抓回 Token。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    base_url, state = mock_login_sites
    acc = Account(
        alias="u_sms",
        role="USER",
        credentials={"phone": encrypt_value("13900000001"), "sms_code": encrypt_value("123456")},
    )
    proj = _make_project(f"{base_url}/sms-login", acc, options={"disable_llm_plan": True})
    sess = AuthManager(proj).api_session("u_sms")
    assert sess.headers.get("Authorization") == "Bearer tok-sms-999"
    assert sess.cookies.get("work_sid") == "sms-cookie"
    assert state["send_sms_clicked"] is False


def test_ai_auto_element_ui_wrapper_checkbox_and_tenant_headers(
    mock_login_sites: tuple[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Element UI 隐藏原生 checkbox + 协议弹窗拦截链接：点击 .el-checkbox__inner 勾选并捕获 Cookie 与多租户头。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    base_url, state = mock_login_sites
    acc = Account(
        alias="u_emp",
        role="ENTERPRISE_ADMIN",
        credentials={"phone": encrypt_value("13802885224"), "sms_code": encrypt_value("992432")},
    )
    proj = _make_project(f"{base_url}/el-sms-login", acc, options={"disable_llm_plan": True})
    sess = AuthManager(proj).api_session("u_emp")
    assert sess.cookies.get("company_token") == "el-cookie-855"
    assert sess.headers.get("x-company-id") == "855"
    assert sess.headers.get("x-team-id") == "0"
    assert sess.headers.get("x-current-department") == "0"
    assert state["send_sms_clicked"] is False


def test_ai_auto_token_only_shortcut(monkeypatch: pytest.MonkeyPatch) -> None:
    """账号只配 Token 时，ai_auto 自动免开浏览器直接返回 Authorization 头。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    acc = Account(alias="u_tok", role="API", credentials={"token": encrypt_value("raw-tok-abc12345")})
    proj = _make_project("http://127.0.0.1:9", acc)
    sess = AuthManager(proj).api_session("u_tok")
    assert sess.headers.get("Authorization") == "Bearer raw-tok-abc12345"


def test_ai_auto_llm_planner_never_sends_plaintext_secrets(
    mock_login_sites: tuple[str, dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开启大模型规划登录时：只发控件结构与凭证字段名，绝不向大模型发送明文手机号或验证码。"""
    from aqa.db.session import init_db

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'models.db'}")
    init_db()
    seed_models(
        {
            "providers": {"p": {"type": "openai"}},
            "models": {
                "test-m": {
                    "provider": "p",
                    "protocol": "openai_chat",
                    "upstream_url": "http://127.0.0.1:9/v1/chat/completions",
                    "upstream_model": "m",
                }
            },
            "routes": {"default": "test-m"},
        }
    )
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    base_url, state = mock_login_sites
    llm_requests: list[str] = []

    class FakeProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            llm_requests.append(raw)
            # 从提示词中的控件清单里动态挑出 idx 返回给本地 Playwright
            payload = json.loads(raw)
            content = payload["messages"][0]["content"]
            marker = "控件清单：\n"
            elems = json.loads(content.split(marker, 1)[1])
            phone_idx = next(e["idx"] for e in elems if "手机" in (e.get("placeholder") or ""))
            code_idx = next(e["idx"] for e in elems if "验证码" in (e.get("placeholder") or ""))
            cb_idx = next(e["idx"] for e in elems if e.get("type") == "checkbox")
            btn_idx = next(e["idx"] for e in elems if e.get("tag") == "button" and e.get("text") == "登录")
            plan = [
                {"action": "fill", "idx": phone_idx, "cred_key": "phone"},
                {"action": "fill", "idx": code_idx, "cred_key": "sms_code"},
                {"action": "check", "idx": cb_idx},
                {"action": "click", "idx": btn_idx},
            ]
            resp = {"content": [{"type": "text", "text": json.dumps(plan)}]}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp).encode("utf-8"))

    proxy_srv = HTTPServer(("127.0.0.1", 0), FakeProxyHandler)
    proxy_port = proxy_srv.server_address[1]
    t = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("AQA_PROXY_URL", f"http://127.0.0.1:{proxy_port}")

    try:
        acc = Account(
            alias="u_llm",
            role="USER",
            credentials={"phone": encrypt_value("13900000001"), "sms_code": encrypt_value("123456")},
        )
        proj = _make_project(f"{base_url}/sms-login", acc)
        sess = AuthManager(proj).api_session("u_llm")
        assert sess.headers.get("Authorization") == "Bearer tok-sms-999"
        assert len(llm_requests) == 1
        # 核心安全断言：发给大模型的请求中含字段名，但绝不含真实手机号与验证码
        assert "phone" in llm_requests[0]
        assert "sms_code" in llm_requests[0]
        assert "13900000001" not in llm_requests[0]
        assert "123456" not in llm_requests[0]
        assert state["send_sms_clicked"] is False
    finally:
        proxy_srv.shutdown()


def test_create_project_defaults_to_ai_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """新建项目接口未显式传 default_auth 时，默认使用 ai_auto。"""
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'ai_auth_default.db'}")
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_JWT_SECRET", "test-jwt-secret-for-ai-auto-auth-0123456789")

    from aqa.api.app import create_app
    from aqa.db import session as db_session

    db_session.reset_engine()
    db_session.init_db()
    with db_session.session_scope() as db:
        ensure_defaults(db)
    with TestClient(create_app()) as client:
        login_r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
        assert login_r.status_code == 200
        hdrs = {"Authorization": f"Bearer {login_r.json()['access_token']}"}
        create_r = client.post(
            "/api/v1/projects",
            headers=hdrs,
            json={"id": "zero-cfg", "code": "ZEROCFG", "name": "免配置登录项目", "description": "只配测试账号即可"},
        )
        assert create_r.status_code == 200, create_r.text
        data = create_r.json()
        assert data["default_auth"]["strategy"] == "ai_auto"
