"""AQA-15/16/17/18/22 浏览器语义定位消歧、按动作等待、批量执行、业务验证与增量快照真实 Chromium 测试。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from aqa.config import AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig
from aqa.exploration import (
    AmbiguousLocatorError,
    BrowserExplorerSession,
    StaleSnapshotRefError,
    verify_business_effect,
)


class _PrecisionServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int]) -> None:
        self.stop_sse = threading.Event()
        self.submit_count = 0
        self.saved_note = ""
        super().__init__(addr, _PrecisionHandler)


class _PrecisionHandler(BaseHTTPRequestHandler):
    server: _PrecisionServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/events":
            # 模拟永不结束的 SSE 长连接，验证不会触发 3.5s networkidle 卡死
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                self.wfile.write(b"data: ping\n\n")
                self.wfile.flush()
                self.server.stop_sse.wait(timeout=10.0)
            except OSError:
                pass
            return

        if self.path == "/app":
            extra_inputs = "".join(
                f"<div><label for='f{i}'>字段{i}</label><input id='f{i}' name='f{i}' placeholder='请输入字段{i}' /></div>"
                for i in range(1, 30)
            )
            html = f"""<!doctype html><html><head><meta charset="utf-8"><title>精密测试台</title></head><body>
            <h1>工单列表</h1>
            <div id="status-msg"></div>
            <div id="persisted-note">{self.server.saved_note}</div>
            <table>
              <tr><td>ORD-1001</td><td><button onclick="document.getElementById('status-msg').textContent='edited-1001'">编辑</button></td></tr>
              <tr><td>ORD-1002</td><td><button onclick="document.getElementById('status-msg').textContent='edited-1002'">编辑</button></td></tr>
            </table>
            <input id="note-input" placeholder="填写备注" />
            <button id="btn-biz-err" onclick="fetch('/api/biz-err', {{method:'POST'}})">触发200业务拒绝</button>
            <button id="btn-fake-save" onclick="fetch('/api/fake-save', {{method:'POST'}}).then(() => document.getElementById('status-msg').textContent='保存成功')">假保存</button>
            <button id="btn-real-save" onclick="fetch('/api/real-save', {{method:'POST', body: document.getElementById('note-input').value}}).then(() => document.getElementById('status-msg').textContent='保存成功')">真保存</button>
            <button id="btn-after" onclick="document.getElementById('status-msg').textContent='SHOULD_NOT_RUN'">后续按钮</button>
            <form id="big-form">{extra_inputs}</form>
            <script>new EventSource('/events');</script>
            </body></html>"""
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else ""
        if self.path == "/api/biz-err":
            self.server.submit_count += 1
            body = json.dumps({"code": 40099, "msg": "余额不足"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/fake-save":
            # 提示成功但不落库
            body = json.dumps({"code": 0, "ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/real-save":
            self.server.saved_note = raw
            body = json.dumps({"code": 0, "ok": True, "note": raw}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


def test_verify_business_effect_rules() -> None:
    """AQA-18: 仅 Toast 或 HTTP 200 无回读/响应体确认必须标为 unverified。"""
    assert verify_business_effect(toast_seen=True)[0] == "unverified"
    assert verify_business_effect(api_status=200)[0] == "unverified"
    assert verify_business_effect(api_status=200, api_biz_ok=False)[0] == "failed"
    assert verify_business_effect(toast_seen=True, reload_verified=False)[0] == "failed"
    assert verify_business_effect(api_status=200, api_biz_ok=True)[0] == "passed"
    assert verify_business_effect(reload_verified=True)[0] == "passed"


def test_browser_precision_sse_wait_batch_and_delta(tmp_path: Path) -> None:
    """真实 Chromium 验证重名按钮消歧、过期快照、SSE 不卡顿、批量遇错即停、刷新丢失与增量快照。"""
    srv = _PrecisionServer(("127.0.0.1", 0))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    proj = ProjectConfig(
        id="prec",
        code="PREC",
        name="Prec",
        repos=[RepoConfig(name="r", path=tmp_path)],
        environment=EnvironmentConfig(base_urls={"web": base}),
        auth=AuthConfig(strategy="static_token"),
    )
    sess = BrowserExplorerSession(proj, "web", tmp_path / "shots", max_steps=30, auto_responsive_probe=False)
    try:
        s1 = sess.start(start_path="/app")
        assert s1["snapshot_mode"] == "full"
        assert s1["snapshot_version"] == 1
        assert "timings_ms" in s1 and "total" in s1["timings_ms"]

        # AQA-15: 两个「编辑」按钮必须抛 AmbiguousLocatorError 并返回候选，不静默点击
        with pytest.raises(AmbiguousLocatorError) as ei:
            sess.click("编辑")
        assert len(ei.value.candidates) == 2
        assert any("ORD-1001" in (c.get("row_text") or "") for c in ei.value.candidates)
        assert any("ORD-1002" in (c.get("row_text") or "") for c in ei.value.candidates)

        # 用 row_key 精准点击 ORD-1002
        s2 = sess.click("编辑", row_key="ORD-1002")
        assert "edited-1002" in s2["body_excerpt"]
        assert s2["snapshot_version"] > s1["snapshot_version"]

        # AQA-15: 旧 snapshot_version 被拒绝
        with pytest.raises(StaleSnapshotRefError):
            sess.click("编辑", row_key="ORD-1001", snapshot_version=1)

        # AQA-17 & AQA-22: 即使页面存在永不结束的 SSE 长连接，fill 不应卡死 3.5s，且同页快照走 delta 节省字符
        t0 = time.monotonic()
        s3 = sess.fill("#f1", "hello")
        elapsed = time.monotonic() - t0
        assert elapsed < 2.8, f"SSE 长连接导致 fill 耗时过长: {elapsed:.2f}s"
        assert s3["snapshot_mode"] == "delta"
        assert s3["delta_stats"]["saved_pct"] >= 30.0
        # 显式 force_full 恢复全量
        s_full = sess.snapshot(force_full=True)
        assert s_full["snapshot_mode"] == "full"
        assert len(s_full["interactive_elements"]) >= 30

        # AQA-16 + AQA-18: run_steps 遇 HTTP 200 业务错误立即停止，绝不执行后续按钮，也不重复提交
        srv.submit_count = 0
        res_biz = sess.run_steps(
            [
                {"action": "click", "target": "#btn-biz-err", "wait_response_url": "/api/biz-err"},
                {"action": "click", "target": "#btn-after"},
            ],
            flow_id="biz-err-stop",
        )
        assert res_biz["status"] == "stopped"
        assert res_biz["stopped_at"] == 0
        assert srv.submit_count == 1
        assert "SHOULD_NOT_RUN" not in (res_biz["final_snapshot"].get("body_excerpt") or "")

        # AQA-18: 假保存 + reload_and_check 拦截「提示成功但刷新丢失」
        res_fake = sess.run_steps(
            [
                {"action": "fill", "target": "#note-input", "value": "MUST-PERSIST"},
                {"action": "click", "target": "#btn-fake-save", "wait_response_url": "/api/fake-save"},
                {"action": "reload_and_check", "target": "#persisted-note", "expect_text": "MUST-PERSIST"},
            ],
            flow_id="fake-save",
        )
        assert res_fake["status"] == "stopped"
        assert res_fake["stopped_at"] == 2

        # AQA-16 + AQA-18: 真保存 + fixtures 参数引用 + assert_api + reload_and_check 全部通过
        res_ok = sess.run_steps(
            [
                {"action": "fill", "target": "#note-input", "value_ref": "order.note"},
                {"action": "click", "target": "#btn-real-save", "wait_response_url": "/api/real-save"},
                {"action": "assert_api", "url_contains": "/api/real-save", "expected_status": 200, "json_equals": {"ok": True}},
                {"action": "reload_and_check", "target": "#persisted-note", "expect_text": "REAL-PERSIST-99"},
            ],
            flow_id="real-save",
            fixtures={"order": {"note": "REAL-PERSIST-99"}},
        )
        assert res_ok["status"] == "completed"
        assert res_ok["completed_steps"] == 4
    finally:
        srv.stop_sse.set()
        sess.close()
        srv.shutdown()
