"""精简零配置 AI 测试升级综合单测与集成测试（零外网依赖、纯本地确定性验证）。

覆盖 4 项已落地能力及地基修复：
1. context.py 脱敏保留业务 code + 15 线程并发写 RunContext.append_jsonl 零损坏；
2. assertions.py AST 反永真守卫（常量 actual、常量变量、自反永真、200 放宽拦截、合法动态放行）；
3. race.py 栅栏并发原语 race_burst()（callable 与 request-dict 形态对比无锁超卖 vs 加锁安全）；
4. trace_dissector.py 合成 Playwright trace.zip 解剖 + dissect_playwright_trace MCP 工具与路径穿越拦截；
5. ui_perception.py SoM 原图零修改渲染 + 被动监听器防误报过滤 + runner.py 图片预览脱敏 + code_map 脏仓缓存；
6. diff_replay.py 跨账号差分越权 5 层防误报（0 误报 / 0 DELETE 重放 / 3/3 复现 / 脱敏保 code）+ scan_cross_actor_auth MCP 工具。
"""

from __future__ import annotations

import io
import json
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from aqa.agent.runner import _extract_tool_result_preview
from aqa.agent.tools import unified_context_tools
from aqa.config import Account, AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig
from aqa.context.code_map_collector import collect_repo_code_map
from aqa.guard.assertions import analyze_script
from aqa.models import Expectation, TestPoint
from aqa.runtime.context import RunContext, redact
from aqa.runtime.race import race_burst
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.runtime.ui_perception import attach_passive_observers, render_som_overlay
from aqa.secrets import encrypt_value, generate_master_key
from aqa.security.diff_replay import run_cross_actor_replay


class _LocalThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    allow_reuse_address = True


def _make_project(
    tmp_path: Path,
    *,
    base_url: str = "http://127.0.0.1:18080",
    accounts: list[Account] | None = None,
    auth: AuthConfig | None = None,
    repo_path: Path | None = None,
) -> ProjectConfig:
    repo = repo_path or (tmp_path / "repo")
    repo.mkdir(parents=True, exist_ok=True)
    return ProjectConfig(
        id="lean-sota",
        code="LEANSOTA",
        name="Lean SOTA Demo",
        repos=[RepoConfig(name="demo", path=repo)],
        environment=EnvironmentConfig(
            base_urls={"api": base_url, "web": base_url},
            allowed_hosts=["127.0.0.1"],
            timeout_s=5.0,
        ),
        auth=auth or AuthConfig(strategy="static_token"),
        accounts=accounts or [],
    )


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (320, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


# ---------------------------------------------------------------- 1. context.py 脱敏与线程安全


def test_context_redaction_preserves_biz_code_and_thread_safe_append_jsonl(tmp_path: Path) -> None:
    sample = {
        "code": 403,
        "msg": "denied",
        "password": "p",
        "token": "t",
        "Authorization": "Bearer x",
        "nested": {"code": 500, "api_key": "k-123"},
    }
    redacted = redact(sample)
    assert redacted["code"] == 403
    assert redacted["msg"] == "denied"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["token"] == "[REDACTED]"
    assert redacted["Authorization"] == "[REDACTED]"
    assert redacted["nested"]["code"] == 500
    assert redacted["nested"]["api_key"] == "[REDACTED]"

    proj = _make_project(tmp_path)
    run_dir = tmp_path / "run-concurrent"
    ctx = RunContext(proj, run_dir)
    ctx.begin_test("tests/test_sample.py::test_parallel_jsonl", "TP-LEANSOTA-0001")

    thread_count = 15
    barrier = threading.Barrier(thread_count)

    def _writer(idx: int) -> None:
        barrier.wait(timeout=5.0)
        ctx.append_jsonl(
            "http",
            {
                "idx": idx,
                "code": 200,
                "msg": f"ok-{idx}",
                "token": f"secret-tok-{idx}",
                "payload": "x" * 200,
            },
        )

    with ThreadPoolExecutor(max_workers=thread_count) as pool:
        list(pool.map(_writer, range(thread_count)))

    assert ctx.current is not None
    assert len(ctx.current.evidence) == 1
    jsonl_path = run_dir / ctx.current.evidence[0]
    assert jsonl_path.exists()

    lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == thread_count
    parsed = [json.loads(ln) for ln in lines]
    assert sorted(item["idx"] for item in parsed) == list(range(thread_count))
    assert all(item["code"] == 200 for item in parsed)
    assert all(item["token"] == "[REDACTED]" for item in parsed)


# ---------------------------------------------------------------- 2. assertions.py 反永真守卫


def _make_tp(key_values: list[str]) -> TestPoint:
    return TestPoint(
        id="TP-LEANSOTA-0002",
        project="lean-sota",
        title="断言反永真测试",
        actor="emp_a",
        priority="P0",
        kinds=["api", "permission"],
        steps=["调用受保护接口并校验状态码"],
        expectations=[Expectation(id="E1", check="api", text="校验预期结果", key_values=key_values)],
    )


def test_assertion_guard_anti_tautology_and_valid_dynamic_checks() -> None:
    # 1) 拒绝纯字面量 actual
    literal_actual = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_literal():
    check("E1", 200, "==", 200)
"""
    res_lit = analyze_script(literal_actual, _make_tp(["200"]))
    assert not res_lit.ok
    assert any("硬编码常量" in e for e in res_lit.errors)

    # 2) 拒绝同函数常量变量 actual
    const_var_actual = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_const_var():
    x = 403
    check("E1", x, "==", 403)
"""
    res_const = analyze_script(const_var_actual, _make_tp(["403"]))
    assert not res_const.ok
    assert any("硬编码常量" in e for e in res_const.errors)

    # 3) 拒绝自反永真
    reflexive = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_reflexive(api):
    r = api("emp_a").get("/api/orders/1")
    check("E1", r.status_code, "==", r.status_code)
"""
    res_refl = analyze_script(reflexive, _make_tp([]))
    assert not res_refl.ok
    assert any("永真断言" in e for e in res_refl.errors)

    # 4) 拒绝拒绝态预期混入 200 放宽校验
    diluted_200 = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_diluted(api):
    r = api("emp_a").get("/api/admin/salary")
    check("E1", r.status_code, "in", [200, 403])
"""
    res_diluted = analyze_script(diluted_200, _make_tp(["403"]))
    assert not res_diluted.ok
    assert any("200" in e for e in res_diluted.errors)

    # 5) 放行合法动态断言：aqa.race_burst() 与 in [401, 403]
    valid_race = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_valid_race(aqa):
    burst = aqa.race_burst({"actor": "emp_a", "method": "POST", "path": "/api/claim"}, count=8)
    check("E1", burst.biz_success_count, "==", 1)
"""
    res_race = analyze_script(valid_race, _make_tp(["1"]))
    assert res_race.ok, res_race.errors

    valid_reject_set = """
from aqa.runtime import check
TEST_POINT_ID = "TP-LEANSOTA-0002"
def test_valid_reject(api):
    r = api("emp_a").get("/api/admin/salary")
    check("E1", r.status_code, "in", [401, 403])
"""
    res_reject = analyze_script(valid_reject_set, _make_tp(["403"]))
    assert res_reject.ok, res_reject.errors


# ---------------------------------------------------------------- 3. race.py 栅栏并发原语


def test_race_burst_detects_oversell_bug_and_passes_locked_endpoint(tmp_path: Path) -> None:
    state = {"bug_stock": 1, "safe_stock": 1}
    safe_lock = threading.Lock()

    class _RaceHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path == "/race-bug":
                # 故意模拟无锁 TOCTOU 超卖漏洞：先读库存 -> 等待 50ms -> 扣减
                cur = state["bug_stock"]
                if cur > 0:
                    time.sleep(0.05)
                    state["bug_stock"] = cur - 1
                    self._send_json(200, {"code": 0, "ok": True, "remaining": state["bug_stock"]})
                else:
                    self._send_json(200, {"code": 40001, "msg": "库存不足"})
                return

            if self.path == "/race-safe":
                with safe_lock:
                    if state["safe_stock"] > 0:
                        state["safe_stock"] -= 1
                        self._send_json(200, {"code": 0, "ok": True, "remaining": state["safe_stock"]})
                    else:
                        self._send_json(200, {"code": 40001, "msg": "库存不足"})
                return

            self._send_json(404, {"code": 404, "msg": "not found"})

    srv = _LocalThreadingHTTPServer(("127.0.0.1", 0), _RaceHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    proj = _make_project(tmp_path, base_url=base_url)
    burst_count = 8

    try:
        # (a) Callable 形态
        with httpx.Client(
            base_url=base_url,
            timeout=5.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
        ) as client:
            state["bug_stock"] = 1
            res_bug_fn = race_burst(lambda: client.post("/race-bug"), count=burst_count)
            assert res_bug_fn.total == burst_count
            assert res_bug_fn.biz_success_count > 1
            assert res_bug_fn.server_error_count == 0
            assert res_bug_fn.spread_ms < 200

            state["safe_stock"] = 1
            res_safe_fn = race_burst(lambda: client.post("/race-safe"), count=burst_count)
            assert res_safe_fn.total == burst_count
            assert res_safe_fn.biz_success_count == 1
            assert res_safe_fn.rejected_count == burst_count - 1
            assert res_safe_fn.server_error_count == 0
            assert res_safe_fn.spread_ms < 200

        # (b) Request-dict 形态（带 project 出口白名单 + RunContext 日志记录）
        run_ctx = RunContext(proj, tmp_path / "race-run")
        run_ctx.begin_test("tests/test_race.py::test_dict_mode", "TP-LEANSOTA-0003")

        state["bug_stock"] = 1
        res_bug_dict = race_burst(
            {"method": "POST", "path": "/race-bug", "json": {"sku": "SKU-1"}},
            count=burst_count,
            project=proj,
            ctx=run_ctx,
        )
        assert res_bug_dict.biz_success_count > 1
        assert res_bug_dict.server_error_count == 0
        assert res_bug_dict.spread_ms < 200

        state["safe_stock"] = 1
        res_safe_dict = race_burst(
            {"method": "POST", "path": "/race-safe", "json": {"sku": "SKU-1"}},
            count=burst_count,
            project=proj,
            ctx=run_ctx,
        )
        assert res_safe_dict.biz_success_count == 1
        assert res_safe_dict.rejected_count == burst_count - 1
        assert res_safe_dict.server_error_count == 0
        assert res_safe_dict.spread_ms < 200
        assert run_ctx.current is not None and len(run_ctx.current.evidence) == 1
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 4. trace_dissector.py & MCP 工具


def _build_synthetic_trace_zip(dest_zip: Path) -> Path:
    trace_lines = [
        json.dumps(
            {
                "type": "before",
                "callId": "call@1",
                "apiName": "locator.click",
                "params": {"selector": "#btn-submit", "token": "secret-param-val"},
                "startTime": 1000.0,
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "log",
                "callId": "call@1",
                "message": "  <div class=\"el-dialog__wrapper\"> intercepts pointer events",
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "after",
                "callId": "call@1",
                "endTime": 1480.0,
                "error": {
                    "error": {
                        "name": "TimeoutError",
                        "message": "locator.click: Timeout 5000ms exceeded; intercepts pointer events",
                    }
                },
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "console",
                "messageType": "error",
                "text": "Submit order failed unexpectedly",
                "time": 1200.0,
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "pageerror",
                "error": {"name": "TypeError", "message": "Cannot read properties of null (reading 'id')"},
                "time": 1260.0,
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "frame-snapshot",
                "snapshot": {
                    "html": [
                        "html",
                        {},
                        [
                            "body",
                            {},
                            [
                                "div",
                                {"class": "el-dialog"},
                                ["span", {"class": "el-dialog__title"}, "审批提交异常确认"],
                                ["div", {"class": "el-message"}, "服务异常，请联系管理员"],
                            ],
                        ],
                    ]
                },
            },
            ensure_ascii=False,
        ),
        json.dumps({"type": "screencast-frame", "timestamp": 1100.0, "sha1": "frame_pre.jpg"}),
        json.dumps({"type": "screencast-frame", "timestamp": 1475.0, "sha1": "frame_fail.jpg"}),
    ]

    network_lines = [
        json.dumps(
            {
                "type": "resource-snapshot",
                "snapshot": {
                    "_resourceType": "fetch",
                    "time": 42.5,
                    "request": {
                        "method": "POST",
                        "url": "http://127.0.0.1/api/orders/submit",
                        "headers": [
                            {"name": "Authorization", "value": "Bearer super-secret-jwt"},
                            {"name": "Content-Type", "value": "application/json"},
                        ],
                        "postData": {"text": json.dumps({"order_id": 101, "password": "plain-password"})},
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {"mimeType": "application/json", "_sha1": "body_sha1.json"},
                    },
                },
            },
            ensure_ascii=False,
        )
    ]

    resp_body = json.dumps({"code": 500, "token": "secret-val", "msg": "db err"}, ensure_ascii=False).encode("utf-8")
    frame_pre = _make_jpeg_bytes((220, 230, 240))
    frame_fail = _make_jpeg_bytes((240, 200, 200))

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("test.trace", "\n".join(trace_lines))
        zf.writestr("test.network", "\n".join(network_lines))
        zf.writestr("resources/body_sha1.json", resp_body)
        zf.writestr("resources/frame_pre.jpg", frame_pre)
        zf.writestr("resources/frame_fail.jpg", frame_fail)
    return dest_zip


async def test_trace_dissector_and_mcp_tool_security(tmp_path: Path) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    trace_zip = _build_synthetic_trace_zip(workdir / "evidence" / "trace-001.zip")
    extract_dir = tmp_path / "frames_out"

    res = dissect_trace_zip(trace_zip, max_actions=20, extract_dir=extract_dir)
    assert res["ok"] is True
    assert res["triage_hint"] == "likely_product_defect"
    assert len(res["actions"]) == 1
    assert res["failed_action"] is not None
    assert "intercepts pointer events" in " ".join(res["failed_action"]["logs"])
    assert res["failed_action"]["params"]["token"] == "[REDACTED]"
    assert any("Submit order failed" in c["text"] for c in res["console_errors"])
    assert any("Cannot read properties of null" in p["message"] for p in res["page_errors"])
    assert "审批提交异常确认" in res["dom_alerts"]["modals"]
    assert "服务异常，请联系管理员" in res["dom_alerts"]["toasts"]

    assert len(res["business_errors"]) == 1
    biz = res["business_errors"][0]
    assert biz["response_body"]["code"] == 500
    assert biz["response_body"]["msg"] == "db err"
    assert biz["response_body"]["token"] == "[REDACTED]"
    assert biz["request_headers"]["Authorization"] == "[REDACTED]"
    assert biz["request_body"]["password"] == "[REDACTED]"

    assert len(res["keyframes"]) == 2
    for kf in res["keyframes"]:
        kf_path = Path(kf)
        assert kf_path.exists()
        with Image.open(kf_path) as im:
            assert im.format == "JPEG"

    # 通过 unified_context_tools 验证 MCP 工具及路径穿越拦截
    outside_zip = _build_synthetic_trace_zip(tmp_path / "outside-secret.zip")
    proj = _make_project(tmp_path, repo_path=workdir / "repo_ro")
    tools = {
        t.name: t.handler
        for t in unified_context_tools(project=proj, workdir=workdir, allowed_read_roots=[workdir])
    }

    ok_resp = await tools["dissect_playwright_trace"]({"trace_path": "evidence/trace-001.zip", "max_actions": 10})
    assert not ok_resp.get("is_error")
    mcp_payload = json.loads(ok_resp["content"][0]["text"])
    assert mcp_payload["ok"] is True
    assert mcp_payload["triage_hint"] == "likely_product_defect"
    assert mcp_payload["business_errors"][0]["response_body"]["code"] == 500
    assert mcp_payload["business_errors"][0]["response_body"]["token"] == "[REDACTED]"

    blocked_rel = await tools["dissect_playwright_trace"]({"trace_path": "../outside-secret.zip"})
    assert blocked_rel.get("is_error") is True
    assert "超出允许读取范围" in blocked_rel["content"][0]["text"]

    blocked_abs = await tools["dissect_playwright_trace"]({"trace_path": str(outside_zip)})
    assert blocked_abs.get("is_error") is True
    assert "超出允许读取范围" in blocked_abs["content"][0]["text"]


# ---------------------------------------------------------------- 5. UI 感知 SoM + 被动过滤 + 预览脱敏 + 脏仓缓存


class _FakeConsoleMsg:
    def __init__(self, msg_type: str, text: str) -> None:
        self.type = msg_type
        self.text = text


class _FakeRequest:
    def __init__(
        self,
        *,
        url: str,
        method: str = "GET",
        resource_type: str = "xhr",
        failure: Any = None,
        headers: dict[str, str] | None = None,
        post_data: str | None = None,
    ) -> None:
        self.url = url
        self.method = method
        self.resource_type = resource_type
        self.failure = failure
        self.headers = headers or {}
        self.post_data = post_data


class _FakeResponse:
    def __init__(
        self,
        *,
        url: str,
        status: int,
        request: _FakeRequest,
        headers: dict[str, str],
        body_text: str,
    ) -> None:
        self.url = url
        self.status = status
        self.request = request
        self.headers = headers
        self._body_text = body_text

    def text(self) -> str:
        return self._body_text


class _FakePage:
    def __init__(self, url: str = "http://127.0.0.1/orders") -> None:
        self.url = url
        self.init_scripts: list[str] = []
        self._handlers: dict[str, list[Any]] = {}

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def on(self, event: str, handler: Any) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload: Any) -> None:
        for fn in self._handlers.get(event, []):
            fn(payload)


def test_som_overlay_passive_observer_filters_image_preview_and_dirty_git_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) SoM 渲染生成可读 JPEG 且原 PNG 字节完全无损
    clean_png = tmp_path / "step-001.png"
    som_jpg = tmp_path / "step-001-som.jpg"
    Image.new("RGB", (800, 600), (248, 250, 252)).save(clean_png, format="PNG")
    orig_png_bytes = clean_png.read_bytes()

    elements = [
        {"idx": 0, "in_modal": True, "rect": {"x": 200, "y": 120, "w": 180, "h": 42}},
        {"idx": 1, "in_modal": False, "rect": {"x": 40, "y": 30, "w": 120, "h": 36}},
    ]
    assert render_som_overlay(clean_png, elements, som_jpg) is True
    assert som_jpg.exists()
    with Image.open(som_jpg) as im:
        assert im.format == "JPEG"
        assert im.size == (800, 600)
    assert clean_png.read_bytes() == orig_png_bytes

    # 2) 被动前端监听器防误报白名单/噪声过滤验证
    page = _FakePage()
    recorded_http: list[dict[str, Any]] = []
    observer = attach_passive_observers(
        page,
        host_allowed=lambda u: "127.0.0.1" in u,
        actor="emp_a",
        surface="web",
        on_http_entry=recorded_http.append,
    )
    assert len(page.init_scripts) == 1

    # 良性 console.error 忽略，真实错误保留
    page.emit("console", _FakeConsoleMsg("error", "ResizeObserver loop limit exceeded"))
    page.emit("console", _FakeConsoleMsg("error", "Failed to load resource: /favicon.ico"))
    page.emit("console", _FakeConsoleMsg("error", "Uncaught ReferenceError: orderTotal is not defined"))

    # console.warn 仅白名单框架水合/ErrorBoundary 放行
    page.emit("console", _FakeConsoleMsg("warning", "Deprecated prop size will be removed"))
    page.emit("console", _FakeConsoleMsg("warning", "[Vue warn]: Hydration node mismatch"))
    page.emit("console", _FakeConsoleMsg("warning", "Minified React error #418"))

    # pageerror 捕获
    page.emit("pageerror", RuntimeError("Unhandled render crash"))

    # requestfailed：外部域名、favicon、ERR_ABORTED 均忽略；允许域名真实网络错误保留
    page.emit("requestfailed", _FakeRequest(url="https://cdn.external.example/app.js", failure="net::ERR_FAILED"))
    page.emit("requestfailed", _FakeRequest(url="http://127.0.0.1/favicon.ico", failure="net::ERR_FAILED"))
    page.emit("requestfailed", _FakeRequest(url="http://127.0.0.1/api/poll", failure="net::ERR_ABORTED"))
    page.emit("requestfailed", _FakeRequest(url="http://127.0.0.1/api/orders", failure="net::ERR_CONNECTION_REFUSED"))

    # HTTP 200 JSON 业务错误码识别与脱敏
    req = _FakeRequest(
        url="http://127.0.0.1/api/orders/create",
        method="POST",
        resource_type="fetch",
        headers={"Authorization": "Bearer raw-secret-token"},
        post_data=json.dumps({"amount": 100, "password": "p1"}),
    )
    resp = _FakeResponse(
        url="http://127.0.0.1/api/orders/create",
        status=200,
        request=req,
        headers={"content-type": "application/json"},
        body_text=json.dumps({"code": 500, "msg": "扣减失败", "token": "resp-secret"}),
    )
    page.emit("response", resp)

    drained = observer.drain_events()
    assert len(drained["console_errors"]) == 1
    assert "orderTotal" in drained["console_errors"][0]["text"]
    assert len(drained["console_warnings"]) == 2
    assert len(drained["page_errors"]) == 1
    assert len(drained["failed_requests"]) == 1
    assert drained["failed_requests"][0]["url"] == "http://127.0.0.1/api/orders"
    assert len(drained["business_errors"]) == 1
    assert drained["business_errors"][0]["code"] == 500

    assert len(recorded_http) == 1
    assert recorded_http[0]["response_body"]["code"] == 500
    assert recorded_http[0]["response_body"]["token"] == "[REDACTED]"
    assert recorded_http[0]["request_headers"]["Authorization"] == "[REDACTED]"
    assert recorded_http[0]["request_body"]["password"] == "[REDACTED]"
    assert observer.drain_events()["console_errors"] == []

    # 3) runner.py 图片预览不泄露 base64
    b64_payload = "AAAA" * 100
    assert _extract_tool_result_preview([{"type": "image", "source": {"data": b64_payload}}]) == "[image]"
    mixed = _extract_tool_result_preview(
        [{"type": "text", "text": "探针截图完成"}, {"type": "image", "source": {"data": b64_payload}}]
    )
    assert mixed == "探针截图完成\n[image]"
    assert "AAAA" not in mixed

    # 4) code_map_collector.py 脏工作区缓存键随未提交编辑自动失效
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    repo = tmp_path / "dirty_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@aqa.local")
    api_file = repo / "app.py"
    api_file.write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/api/v1/items')\ndef list_items():\n    return []\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init api")

    meta_clean_1 = collect_repo_code_map(
        [{"name": "svc", "local_path": str(repo)}], tmp_path / "cm1", project_id="dirty-proj"
    )
    key_clean = meta_clean_1["repos"][0]["cache_key"]
    assert "_dirty_" not in key_clean
    assert meta_clean_1["repos"][0]["cache_hit"] is False
    assert meta_clean_1["backend_apis_count"] == 1

    meta_clean_2 = collect_repo_code_map(
        [{"name": "svc", "local_path": str(repo)}], tmp_path / "cm2", project_id="dirty-proj"
    )
    assert meta_clean_2["repos"][0]["cache_key"] == key_clean
    assert meta_clean_2["repos"][0]["cache_hit"] is True

    # 未 commit 编辑 1：缓存键切换且检测到新增接口
    api_file.write_text(
        api_file.read_text(encoding="utf-8")
        + "\n@app.get('/api/v1/orders')\ndef list_orders():\n    return []\n",
        encoding="utf-8",
    )
    meta_dirty_1 = collect_repo_code_map(
        [{"name": "svc", "local_path": str(repo)}], tmp_path / "cm3", project_id="dirty-proj"
    )
    key_dirty_1 = meta_dirty_1["repos"][0]["cache_key"]
    assert "_dirty_" in key_dirty_1
    assert key_dirty_1 != key_clean
    assert meta_dirty_1["repos"][0]["cache_hit"] is False
    assert meta_dirty_1["backend_apis_count"] == 2

    # 未 commit 编辑 2：缓存键再次变化
    api_file.write_text(
        api_file.read_text(encoding="utf-8")
        + "\n@app.get('/api/v1/invoices')\ndef list_invoices():\n    return []\n",
        encoding="utf-8",
    )
    meta_dirty_2 = collect_repo_code_map(
        [{"name": "svc", "local_path": str(repo)}], tmp_path / "cm4", project_id="dirty-proj"
    )
    key_dirty_2 = meta_dirty_2["repos"][0]["cache_key"]
    assert "_dirty_" in key_dirty_2
    assert key_dirty_2 != key_dirty_1
    assert meta_dirty_2["backend_apis_count"] == 3


# ---------------------------------------------------------------- 6. diff_replay.py 越权引擎 & MCP 工具


async def test_cross_actor_diff_replay_zero_fp_and_mcp_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))

    admin_tok = "admin_tok_secret_value_001"
    dept10_tok = "dept10_tok_secret_value_002"
    dept20_tok = "dept20_tok_secret_value_003"
    resp_secret = "resp_internal_secret_999"

    call_stats = {"delete_calls": 0, "me_logged_in_calls": 0}
    stats_lock = threading.Lock()

    class _AuthDemoHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _actor_from_auth(self) -> str | None:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth == f"Bearer {admin_tok}":
                return "admin"
            if auth == f"Bearer {dept10_tok}":
                return "dept10"
            if auth == f"Bearer {dept20_tok}":
                return "dept20"
            return None

        def do_DELETE(self) -> None:
            with stats_lock:
                call_stats["delete_calls"] += 1
            self._send_json(200, {"code": 0, "deleted": True})

        def do_GET(self) -> None:
            actor = self._actor_from_auth()

            # ---- 安全端点（必须 0 误报）
            if self.path == "/api/safe-403":
                if actor == "admin":
                    self._send_json(200, {"code": 0, "data": {"panel": "admin-only"}})
                else:
                    self._send_json(403, {"code": 403, "msg": "forbidden"})
                return

            if self.path == "/api/safe-biz-403":
                if actor == "admin":
                    self._send_json(200, {"code": 0, "data": {"report": "confidential"}})
                else:
                    self._send_json(200, {"code": 403, "msg": "无权限"})
                return

            if self.path == "/api/safe-empty":
                if actor == "admin":
                    self._send_json(200, {"code": 0, "data": [{"id": 501, "dept_id": 10}], "total": 1})
                elif actor is None:
                    self._send_json(401, {"code": 401, "msg": "unauthorized"})
                else:
                    self._send_json(200, {"code": 0, "data": [], "total": 0})
                return

            if self.path == "/api/me":
                if actor is None:
                    self._send_json(401, {"code": 401, "msg": "unauthorized"})
                else:
                    with stats_lock:
                        call_stats["me_logged_in_calls"] += 1
                    self._send_json(200, {"code": 0, "data": {"id": actor, "dept_id": 20 if actor == "dept20" else 10}})
                return

            # ---- 存在真实越权漏洞的端点（必须全部检出且 3/3 复现）
            if self.path == "/api/public-leak/orders/101":
                # 漏加鉴权：匿名即可读完整订单
                if actor is None or actor == "admin":
                    self._send_json(
                        200,
                        {"code": 0, "data": {"id": 101, "dept_id": 10, "owner": "u10", "token": resp_secret}},
                    )
                else:
                    self._send_json(403, {"code": 403, "msg": "forbidden"})
                return

            if self.path == "/api/orders/101":
                # 水平越权 BOLA/IDOR：匿名被拦截，但 dept20 能拿到 dept10 的订单
                if actor is None:
                    self._send_json(401, {"code": 401, "msg": "unauthorized"})
                else:
                    self._send_json(
                        200,
                        {"code": 0, "data": {"id": 101, "dept_id": 10, "owner": "u10", "token": resp_secret}},
                    )
                return

            if self.path == "/api/admin/salary/list":
                # 垂直越权 BFLA + 敏感薪资泄露：匿名被拦，但低权 dept20 能读取管理员薪资列表
                if actor is None:
                    self._send_json(401, {"code": 401, "msg": "unauthorized"})
                else:
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": [{"id": 1, "name": "Alice", "salary": 35000, "dept_id": 10}],
                            "token": resp_secret,
                        },
                    )
                return

            self._send_json(404, {"code": 404, "msg": "not found"})

    srv = _LocalThreadingHTTPServer(("127.0.0.1", 0), _AuthDemoHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    accounts = [
        Account(
            alias="admin",
            role="admin",
            attributes={"dept_id": 10, "user_id": "u_admin"},
            credentials={"token": encrypt_value(admin_tok)},
        ),
        Account(
            alias="dept10",
            role="emp",
            attributes={"dept_id": 10, "user_id": "u10"},
            credentials={"token": encrypt_value(dept10_tok)},
        ),
        Account(
            alias="dept20",
            role="emp",
            attributes={"dept_id": 20, "user_id": "u20"},
            credentials={"token": encrypt_value(dept20_tok)},
        ),
    ]
    proj = _make_project(tmp_path, base_url=base_url, accounts=accounts, auth=AuthConfig(strategy="static_token"))

    workdir = tmp_path / "replay_work"
    http_log = workdir / "evidence" / "http.jsonl"
    http_log.parent.mkdir(parents=True, exist_ok=True)

    baseline_entries = [
        {
            "actor": "admin",
            "method": "GET",
            "url": f"{base_url}/api/safe-403",
            "status": 200,
            "response_body": {"code": 0, "data": {"panel": "admin-only"}},
        },
        {
            "actor": "admin",
            "method": "GET",
            "url": f"{base_url}/api/safe-biz-403",
            "status": 200,
            "response_body": {"code": 0, "data": {"report": "confidential"}},
        },
        {
            "actor": "admin",
            "method": "GET",
            "url": f"{base_url}/api/safe-empty",
            "status": 200,
            "response_body": {"code": 0, "data": [{"id": 501, "dept_id": 10}], "total": 1},
        },
        {
            "actor": "admin",
            "method": "DELETE",
            "url": f"{base_url}/api/orders/delete",
            "status": 200,
            "response_body": {"code": 0, "deleted": True},
        },
        {
            "actor": "dept10",
            "method": "GET",
            "url": f"{base_url}/api/me",
            "status": 200,
            "response_body": {"code": 0, "data": {"id": "dept10", "dept_id": 10}},
        },
        {
            "actor": "admin",
            "method": "GET",
            "url": f"{base_url}/api/public-leak/orders/101",
            "status": 200,
            "response_body": {"code": 0, "data": {"id": 101, "dept_id": 10, "owner": "u10", "token": resp_secret}},
        },
        {
            "actor": "dept10",
            "method": "GET",
            "url": f"{base_url}/api/orders/101",
            "status": 200,
            "response_body": {"code": 0, "data": {"id": 101, "dept_id": 10, "owner": "u10", "token": resp_secret}},
        },
        {
            "actor": "admin",
            "method": "GET",
            "url": f"{base_url}/api/admin/salary/list",
            "status": 200,
            "response_body": {
                "code": 0,
                "data": [{"id": 1, "name": "Alice", "salary": 35000, "dept_id": 10}],
                "token": resp_secret,
            },
        },
    ]
    http_log.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in baseline_entries) + "\n",
        encoding="utf-8",
    )

    try:
        res = run_cross_actor_replay(proj, [http_log], max_endpoints=25, repro_times=2)
        assert res["skipped_challengers"] == {}
        assert call_stats["delete_calls"] == 0
        assert call_stats["me_logged_in_calls"] == 0

        findings = res["findings"]
        found_paths = {f["url_path"] for f in findings}
        safe_paths = {"/api/safe-403", "/api/safe-biz-403", "/api/safe-empty", "/api/orders/delete", "/api/me"}
        assert found_paths.isdisjoint(safe_paths), f"安全端点出现误报: {found_paths & safe_paths}"

        assert any(
            f["url_path"] == "/api/public-leak/orders/101"
            and f["kind"] == "unauthenticated_access"
            and f["challenger_actor"] == "anonymous"
            for f in findings
        )
        assert any(
            f["url_path"] == "/api/orders/101"
            and f["kind"] == "bola_idor"
            and f["challenger_actor"] == "dept20"
            for f in findings
        )
        assert any(
            f["url_path"] == "/api/admin/salary/list"
            and f["kind"] in ("bfla_privilege_escalation", "bopla_sensitive_exposure")
            and f["challenger_actor"] in ("dept20", "dept10")
            for f in findings
        )

        # 验证 3/3 复现、凭证完全脱敏且保留业务 code
        for finding in findings:
            assert finding["repro_count"] == 3
            assert finding["repro_total"] == 3
            blob = json.dumps(finding, ensure_ascii=False)
            assert admin_tok not in blob
            assert dept10_tok not in blob
            assert dept20_tok not in blob
            assert resp_secret not in blob
            assert '"code": 0' in finding["evidence_summary"]

        # 通过 unified_context_tools 验证 scan_cross_actor_auth MCP 工具
        tools = {
            t.name: t.handler
            for t in unified_context_tools(project=proj, workdir=workdir, allowed_read_roots=[workdir])
        }
        mcp_resp = await tools["scan_cross_actor_auth"](
            {"http_log_path": "evidence/http.jsonl", "max_endpoints": 25, "repro_times": 2}
        )
        assert not mcp_resp.get("is_error")
        mcp_data = json.loads(mcp_resp["content"][0]["text"])
        mcp_paths = {f["url_path"] for f in mcp_data["findings"]}
        assert mcp_paths == {"/api/public-leak/orders/101", "/api/orders/101", "/api/admin/salary/list"}
        assert call_stats["delete_calls"] == 0
        assert call_stats["me_logged_in_calls"] == 0

        # 路径穿越防护校验
        outside_log = tmp_path / "outside-http.jsonl"
        outside_log.write_text("{}\n", encoding="utf-8")
        blocked = await tools["scan_cross_actor_auth"]({"http_log_path": "../outside-http.jsonl"})
        assert blocked.get("is_error") is True
        assert "超出允许读取范围" in blocked["content"][0]["text"]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 7. Node/Express + Angular 静态图谱与登录韧性


def test_code_map_extracts_express_nestjs_and_angular_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    repo = tmp_path / "juice-mini"
    (repo / "routes").mkdir(parents=True)
    (repo / "frontend" / "src" / "app").mkdir(parents=True)

    (repo / "package.json").write_text(
        json.dumps({"name": "juice-mini", "dependencies": {"express": "^4.19.0", "@angular/core": "^18.0.0"}}),
        encoding="utf-8",
    )
    (repo / "server.ts").write_text(
        """
import express from 'express'
const app = express()
app.get('/rest/basket/:id', basketHandler)
app.post('/api/BasketItems/', addItem)
app.route('/rest/products/reviews').post(likeReview).get(listReviews)
""",
        encoding="utf-8",
    )
    (repo / "routes" / "admin.controller.ts").write_text(
        """
import { Controller, Get, Post } from '@nestjs/common'
@Controller('/api/admin')
export class AdminController {
  @Get('/users')
  listUsers() {}
  @Post('/reset')
  reset() {}
}
""",
        encoding="utf-8",
    )
    (repo / "frontend" / "src" / "app" / "app-routing.module.ts").write_text(
        """
import { Routes } from '@angular/router'
const routes: Routes = [
  { path: 'login', component: LoginComponent },
  { path: 'search', component: SearchResultComponent },
  { path: 'basket', component: BasketComponent },
]
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "cm_out"
    meta = collect_repo_code_map(
        [{"name": "juice-mini", "local_path": str(repo)}],
        out_dir,
        project_id="juice-mini-test",
    )
    backend_apis = json.loads((out_dir / "backend_apis.json").read_text(encoding="utf-8"))
    frontend_routes = json.loads((out_dir / "frontend_routes.json").read_text(encoding="utf-8"))

    api_pairs = {(ep["method"], ep["path"]) for ep in backend_apis}
    assert ("GET", "/rest/basket/:id") in api_pairs
    assert ("POST", "/api/BasketItems/") in api_pairs
    assert ("POST", "/rest/products/reviews") in api_pairs
    assert ("GET", "/rest/products/reviews") in api_pairs
    assert ("GET", "/api/admin/users") in api_pairs
    assert ("POST", "/api/admin/reset") in api_pairs

    fe_paths = {r["path"] for r in frontend_routes}
    assert {"/login", "/search", "/basket"}.issubset(fe_paths)
    stacks = meta["repos"][0]["tech_stacks"]
    assert "node/express" in stacks
    assert "frontend/angular" in stacks


def test_execute_login_steps_skips_invisible_or_fading_pre_fill_click() -> None:
    from aqa.runtime.auth import _execute_login_steps

    events: list[tuple[str, Any]] = []

    class _FakeLoc:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        @property
        def first(self) -> _FakeLoc:
            return self

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            # idx=1 模拟已淡出不可见的 Cookie 横幅；idx=2 模拟正在动画超时
            return self.idx != 1

        def click(self, timeout: int = 5000) -> None:
            if self.idx == 2:
                raise TimeoutError("fading banner click timeout")
            events.append(("click", self.idx))

        def fill(self, value: str, timeout: int = 5000) -> None:
            events.append(("fill", (self.idx, value)))

    class _FakePage:
        def locator(self, selector: str) -> _FakeLoc:
            idx = int(selector.split('"')[1])
            return _FakeLoc(idx)

    steps = [
        {"action": "click", "idx": 1},  # invisible cookie banner -> skipped
        {"action": "click", "idx": 2},  # pre-fill fading banner timeout -> suppressed
        {"action": "fill", "idx": 3, "cred_key": "email"},
        {"action": "fill", "idx": 4, "cred_key": "password"},
        {"action": "click", "idx": 5},  # final submit -> executed
    ]
    submitted = _execute_login_steps(
        _FakePage(),
        steps,
        {"email": "alice_aqa@juice-sh.op", "password": "secret"},
    )
    assert submitted is True
    assert events == [
        ("fill", (3, "alice_aqa@juice-sh.op")),
        ("fill", (4, "secret")),
        ("click", 5),
    ]


# ---------------------------------------------------------------- 8. 四项灰盒覆盖与防误报升级单测


def test_diff_replay_skips_public_catalog_and_flags_admin_or_pii_unauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    alice_tok = "alice_tok_public_catalog_001"

    class _CatalogHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.startswith("/rest/products/search"):
                self._send_json(200, {"status": "success", "data": [{"id": 1, "name": "Apple Juice", "price": 1.99}]})
                return
            if self.path == "/rest/languages":
                self._send_json(200, {"data": [{"key": "en", "lang": "English"}, {"key": "zh_CN", "lang": "中文"}]})
                return
            if self.path == "/rest/admin/application-configuration":
                self._send_json(200, {"config": {"application": {"name": "Shop"}, "challenges": {"showHints": True}}})
                return
            if self.path == "/api/catalog/suppliers":
                # 路径看似公开但响应泄露明文邮箱与密码哈希 -> 必须被拦截检出
                self._send_json(
                    200,
                    {"data": [{"id": 9, "email": "ops@shop.local", "password_hash": "e10adc3949ba59abbe56e057f20f883e"}]},
                )
                return
            self._send_json(404, {"error": "not found"})

    srv = _LocalThreadingHTTPServer(("127.0.0.1", 0), _CatalogHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        proj = _make_project(
            tmp_path,
            base_url=base_url,
            accounts=[
                Account(
                    alias="alice",
                    role="CUSTOMER",
                    attributes={"user_id": 26},
                    credentials={"token": encrypt_value(alice_tok)},
                )
            ],
        )
        http_log = tmp_path / "http.jsonl"
        entries = [
            {
                "method": "GET",
                "url": f"{base_url}/rest/products/search?q=apple",
                "status": 200,
                "actor": "alice",
                "response_body": {"status": "success", "data": [{"id": 1, "name": "Apple Juice", "price": 1.99}]},
            },
            {
                "method": "GET",
                "url": f"{base_url}/rest/languages",
                "status": 200,
                "actor": "alice",
                "response_body": {"data": [{"key": "en", "lang": "English"}, {"key": "zh_CN", "lang": "中文"}]},
            },
            {
                "method": "GET",
                "url": f"{base_url}/rest/admin/application-configuration",
                "status": 200,
                "actor": "alice",
                "response_body": {"config": {"application": {"name": "Shop"}, "challenges": {"showHints": True}}},
            },
            {
                "method": "GET",
                "url": f"{base_url}/api/catalog/suppliers",
                "status": 200,
                "actor": "alice",
                "response_body": {
                    "data": [{"id": 9, "email": "ops@shop.local", "password_hash": "e10adc3949ba59abbe56e057f20f883e"}]
                },
            },
        ]
        http_log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        res = run_cross_actor_replay(proj, [http_log], max_endpoints=10, repro_times=1)
        flagged_paths = {f["url_path"] for f in res["findings"]}
        assert "/rest/products/search" not in flagged_paths
        assert "/rest/languages" not in flagged_paths
        assert "/rest/admin/application-configuration" in flagged_paths
        assert "/api/catalog/suppliers" in flagged_paths
    finally:
        srv.shutdown()
        srv.server_close()


def test_code_risk_hints_and_coverage_ledger_sharding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aqa.context.code_map_collector import collect_repo_risk_hints
    from aqa.context.hub import build_coverage_ledger

    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    repo = tmp_path / "mini-shop"
    (repo / "routes").mkdir(parents=True)
    (repo / "frontend" / "src" / "app").mkdir(parents=True)
    (repo / "server.ts").write_text(
        """
import express from 'express'
const app = express()
app.get('/rest/admin/config', adminConfig)
app.get('/rest/basket/:id', getBasket)
app.post('/rest/basket/:id/checkout', checkout)
app.put('/rest/basket/:id', updateBasket)
app.get('/api/Wallets', listWallets)
app.post('/api/Wallets', createWallet)
app.put('/api/Wallets/:id', updateWallet)
app.get('/api/Addresses', listAddresses)
app.post('/api/Addresses', createAddress)
app.get('/api/Web3/sandbox', web3Sandbox)
app.post('/api/Web3/mint', web3Mint)
app.put('/api/Web3/nft', web3Nft)
app.post('/api/Users', createUser)
""",
        encoding="utf-8",
    )
    (repo / "routes" / "search.ts").write_text(
        """
export function search(req, res) {
  models.sequelize.query(`SELECT * FROM Products WHERE name LIKE '%${req.query.q}%'`)
  UserModel.create(req.body)
  res.redirect(req.query.to)
}
""",
        encoding="utf-8",
    )
    (repo / "frontend" / "src" / "app" / "app-routing.module.ts").write_text(
        """
import { Routes } from '@angular/router'
const routes: Routes = [
  { path: 'search', component: SearchComponent },
  { path: 'administration', component: AdminComponent },
  { path: 'wallet', component: WalletComponent },
  { path: 'web3-sandbox', component: Web3Component },
]
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "cm"
    meta = collect_repo_code_map([{"name": "mini-shop", "local_path": str(repo)}], out_dir, project_id="mini-shop")
    apis = json.loads((out_dir / "backend_apis.json").read_text(encoding="utf-8"))
    routes = json.loads((out_dir / "frontend_routes.json").read_text(encoding="utf-8"))
    hints = json.loads((out_dir / "code_risk_hints.json").read_text(encoding="utf-8"))

    assert meta["risk_hints_count"] == len(hints)
    hint_kinds = {h["kind"] for h in hints}
    assert {"missing_route_auth", "raw_query_interpolation", "unfiltered_mass_assignment", "unvalidated_path_or_redirect"}.issubset(
        hint_kinds
    )
    assert collect_repo_risk_hints([{"name": "mini-shop", "local_path": str(repo)}], apis)

    # 仅覆盖了 GET /rest/basket/6，校验账本准确统计已覆盖/未覆盖分片且核心业务模块排在生僻安全模块之前
    ledger = build_coverage_ledger(
        apis,
        routes,
        hints,
        [{"title": "basket", "steps": ["visit /search"], "trace": {"api_endpoints": ["GET /rest/basket/6"]}}],
        visited_urls=["http://127.0.0.1:13000/#/search"],
    )
    assert ledger["covered_apis_count"] == 1
    assert ledger["total_apis"] >= 12
    shard_map = {s["module_key"]: s for s in ledger["shards"]}
    assert "basket" in shard_map and shard_map["basket"]["covered_apis"] == 1
    assert "wallet" in shard_map and shard_map["wallet"]["business_tier"] == "core_business"
    assert "address" in shard_map and shard_map["address"]["business_tier"] == "core_business"
    assert "web3" in shard_map and shard_map["web3"]["business_tier"] == "specialized_security"
    shard_order = [s["module_key"] for s in ledger["shards"]]
    assert shard_order.index("wallet") < shard_order.index("web3")
    assert shard_order.index("address") < shard_order.index("web3")
    uncovered_fe_paths = [r["path"] for r in ledger["uncovered_frontend_routes"]]
    assert "/search" not in uncovered_fe_paths
    assert uncovered_fe_paths.index("/wallet") < uncovered_fe_paths.index("/web3-sandbox")
    assert ledger["uncovered_frontend_routes"][0]["high_priority"] is True


def test_browser_explorer_goto_hash_route_normalization(tmp_path: Path) -> None:
    from aqa.exploration import BrowserExplorerSession

    proj = _make_project(tmp_path, base_url="http://127.0.0.1:13000/#/login")
    sess = BrowserExplorerSession(proj, "web", tmp_path / "shots")
    sess._uses_hash_routing = True

    assert sess._normalize_goto_target("/administration") == "/#/administration"
    assert sess._normalize_goto_target("/#/score-board") == "/#/score-board"
    assert sess._normalize_goto_target("/ftp/acquisitions.md") == "/ftp/acquisitions.md"
    assert sess._normalize_goto_target("/api/Users/") == "/api/Users/"
    assert sess._normalize_goto_target("http://127.0.0.1:13000/#/basket") == "http://127.0.0.1:13000/#/basket"


def test_upsert_case_defect_deduplicates_across_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aqa.db.session import init_db, reset_engine, session_scope
    from aqa.db.tables import DefectRow, ProjectRow, TestCaseRow, TestRunRow, VersionRow
    from aqa.workflows.defects import _upsert_case_defect

    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'dedup.db'}")
    reset_engine()
    init_db()
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="p-dedup", code="DD", name="Dedup"))
            db.flush()
            ver = VersionRow(id="v-dedup", project_id="p-dedup", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            db.add(TestRunRow(id="run-stage6", project_id="p-dedup", version_id="v-dedup", kind="requirement", status="completed"))
            tc = TestCaseRow(
                id="tc-dedup",
                code="TP-DD-0001",
                project_id="p-dedup",
                version_id="v-dedup",
                title="水平越权校验",
                module="basket",
                dimension="security",
                priority="P0",
                actor="alice",
                steps=["step1"],
                expectations=[],
                status="approved",
            )
            db.add(tc)
            db.flush()

            d1, new1 = _upsert_case_defect(
                db,
                project_id="p-dedup",
                version_id="v-dedup",
                requirement_id=None,
                test_case_id="tc-dedup",
                title="[TP-DD-0001] 水平越权校验",
                severity="major",
                defect_type="功能/接口缺陷",
                auto_confirm=False,
                steps=["step1"],
                expected="403",
                actual="200",
                root_cause="short",
                evidence=["run:r1"],
                repro_count=2,
                repro_total=2,
                source_kind="executable",
                created_by={"workflow": "script_generation"},
                is_verified=True,
                attempts=[
                    {"attempt_id": "dd-att-1", "outcome": "failed", "is_verified": True, "is_independent_repro": False},
                    {"attempt_id": "dd-att-2", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                ],
            )
            d2, new2 = _upsert_case_defect(
                db,
                project_id="p-dedup",
                version_id="v-dedup",
                requirement_id=None,
                test_case_id="tc-dedup",
                source_run_id="run-stage6",
                title="[TP-DD-0001] 水平越权校验",
                severity="critical",
                defect_type="越权放行",
                auto_confirm=False,
                steps=["step1"],
                expected="403",
                actual="200",
                root_cause="detailed root cause from stage 6",
                evidence=["run:r1", "run:r2"],
                repro_count=3,
                repro_total=3,
                source_kind="executable",
                created_by={"workflow": "test_execution"},
                is_verified=True,
                attempts=[
                    {"attempt_id": "dd-att-1", "outcome": "failed", "is_verified": True, "is_independent_repro": False},
                    {"attempt_id": "dd-att-2", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                    {"attempt_id": "dd-att-3", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                ],
            )
            assert new1 is True
            assert new2 is False
            assert d1.id == d2.id
            assert d2.severity == "critical"
            assert d2.defect_type == "越权放行"
            assert d2.source_run_id == "run-stage6"
            assert d2.evidence == ["run:r1", "run:r2"]
            assert d2.repro_count == 3
            assert db.query(DefectRow).filter_by(project_id="p-dedup").count() == 1
    finally:
        reset_engine()
