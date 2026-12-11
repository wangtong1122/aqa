"""端到端测试运行时与执行引擎：假 HTTP 服务、鉴权插件、出口白名单、证据脱敏、缺陷自动复现。"""

from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

from aqa.execution import run_pytest
from aqa.models import DefectCandidate, DefectStatus, Expectation, ScriptManifest, TestPoint
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store
from aqa.workflows import reproduce_defect


class _FakeHandler(BaseHTTPRequestHandler):
    fail_rate_api = True

    def log_message(self, format: str, *args) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/login":
            if body.get("user") == "pm_lin" and body.get("pw") == "secret-pw":
                resp = json.dumps({"token": "tok-pm-lin"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "sid=cookie-secret; HttpOnly")
                self.end_headers()
                self.wfile.write(resp)
                return
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/api/person-rate/list":
            if self.headers.get("Authorization") != "Bearer tok-pm-lin":
                self.send_response(401)
                self.end_headers()
                return
            code = 200 if self.fail_rate_api else 403
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"rows": [{"deptId": 2020}] if code == 200 else []}).encode())
            return
        self.send_response(404)
        self.end_headers()


@pytest.fixture
def fake_server():
    server = HTTPServer(("127.0.0.1", 0), _FakeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


def _setup_project(tmp_path: Path, base_url: str, monkeypatch: pytest.MonkeyPatch) -> Store:
    key = generate_master_key()
    monkeypatch.setenv("AQA_SECRET_KEY", key)
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))

    proj_dir = tmp_path / "config" / "projects" / "demo"
    proj_dir.mkdir(parents=True)
    repo_dir = tmp_path / "repo"
    (repo_dir / "docs").mkdir(parents=True)

    proj = {
        "id": "demo",
        "code": "DEMO",
        "name": "Demo SUT",
        "repos": [{"name": "demo", "path": str(repo_dir), "docs_dir": "docs"}],
        "environment": {"base_urls": {"api": base_url}, "data_prefix": "[AQA-TEST]"},
        "auth": {
            "options": {
                "login_path": "/login",
                "login_body": {"user": "{cred.user}", "pw": "{cred.pw}"},
                "token_jsonpath": "$.token",
            }
        },
        "accounts": [
            {
                "alias": "pm_lin",
                "role": "PROJ_MGR",
                "credentials": {"user": encrypt_value("pm_lin"), "pw": encrypt_value("secret-pw")},
            }
        ],
    }
    (proj_dir / "project.yaml").write_text(yaml.safe_dump(proj, allow_unicode=True), encoding="utf-8")
    return Store("demo", root=tmp_path / "workspace")


def test_run_pytest_auth_evidence_redaction_and_repro(tmp_path: Path, fake_server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _setup_project(tmp_path, fake_server, monkeypatch)
    script = tmp_path / "test_tp_demo_0001.py"
    script.write_text(
        """
from aqa.runtime import check

TEST_POINT_ID = "TP-DEMO-0001"

def test_rate_access(api):
    r = api("pm_lin").get("/api/person-rate/list")
    check("E1", r.status_code, "==", 403)
""",
        encoding="utf-8",
    )

    # 1. 服务端返回 200（模拟越权缺陷）-> 断言失败，记录证据且 Authorization 已脱敏
    _FakeHandler.fail_rate_api = True
    run1 = run_pytest("demo", [script], kind="script_trial")
    assert run1.exit_code != 0
    assert run1.outcomes[0].outcome == "failed"
    assert run1.outcomes[0].expectation_results[0]["expectation_id"] == "E1"
    assert run1.outcomes[0].expectation_results[0]["passed"] is False

    http_logs = list((store.run_dir(run1.id) / "evidence").rglob("http.jsonl"))
    assert http_logs, "应生成 http.jsonl 证据"
    raw_log = http_logs[0].read_text(encoding="utf-8")
    assert "tok-pm-lin" not in raw_log
    assert "cookie-secret" not in raw_log
    assert "[REDACTED]" in raw_log

    # 2. 缺陷复现 2 次均在同一预期 E1 失败 -> 进入 PENDING_REVIEW
    tp = store.save_tp_new_version(
        TestPoint(
            id="TP-DEMO-0001", project="demo", title="越权单价", actor="pm_lin", priority="P0",
            kinds=["api"], steps=["GET /api/person-rate/list"],
            expectations=[Expectation(id="E1", check="api", text="403", key_values=["403"])],
        )
    )
    store.approve_tp(tp.id, reviewer="qa")
    store.save_script(ScriptManifest(test_point_id=tp.id, test_point_version=1, version=0, file=script.name, assertions=[]), script)
    defect = DefectCandidate(
        id="DEF-1", project="demo", title="越权", test_point_id=tp.id, steps=["GET"], expected="403",
        actual="200", source_run_id=run1.id, status=DefectStatus.PENDING_REPRO,
    )
    store.save_defect(defect)
    reproduce_defect("demo", "DEF-1", times=2)
    after = store.get_defect("DEF-1")
    assert after.status == DefectStatus.PENDING_REVIEW
    assert after.repro_passed == 2 and len(after.repro_run_ids) == 2

    # 3. 服务端修复为返回 403 -> 脚本通过；非白名单主机被拦截
    _FakeHandler.fail_rate_api = False
    run2 = run_pytest("demo", [script], kind="regression")
    assert run2.exit_code == 0 and run2.outcomes[0].outcome == "passed"

    blocked_script = tmp_path / "test_blocked.py"
    blocked_script.write_text(
        """
import pytest
TEST_POINT_ID = "TP-DEMO-0001"
def test_egress_blocked(api):
    with pytest.raises(PermissionError):
        api("pm_lin").get("http://example.com/nope")
""",
        encoding="utf-8",
    )
    run3 = run_pytest("demo", [blocked_script], kind="script_trial")
    assert run3.exit_code == 0


def test_finops_aes_ecb_helper() -> None:
    auth_path = Path(__file__).resolve().parents[1] / "config" / "projects" / "finops" / "auth.py"
    spec = importlib.util.spec_from_file_location("finops_auth_test", auth_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    enc = mod.encrypt_aes_ecb("13800138002", "1234567890abcdef")
    assert enc and "13800138002" not in enc
    with pytest.raises(ValueError):
        mod.encrypt_aes_ecb("13800138002", "too-short")


def test_register_cleanup_runs_lifo_on_failure(tmp_path: Path, fake_server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_project(tmp_path, fake_server, monkeypatch)
    marker = tmp_path / "cleanup_order.txt"
    script = tmp_path / "test_cleanup.py"
    script.write_text(
        f"""
from pathlib import Path
from aqa.runtime import check

TEST_POINT_ID = "TP-DEMO-0009"

def test_cleanup_even_if_failed(aqa):
    log = Path({str(marker)!r})
    aqa.register_cleanup(lambda: log.open("a").write("first\\n"), "删除主记录")
    aqa.register_cleanup(lambda: log.open("a").write("second\\n"), "删除明细记录")
    check("E1", 200, "==", 403)
""",
        encoding="utf-8",
    )
    run = run_pytest("demo", [script], kind="script_trial")
    assert run.exit_code != 0
    assert marker.read_text(encoding="utf-8").splitlines() == ["second", "first"]
    assert len(run.outcomes[0].cleanup_results) == 2
    assert all(c["ok"] for c in run.outcomes[0].cleanup_results)
