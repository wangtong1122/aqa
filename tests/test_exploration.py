"""AI 自主探索测试：真实 Playwright 浏览器会话、危险按钮守卫、JS报错/500捕获、截图落盘与 API 闭环。"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aqa.config import AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.exploration import BrowserExplorerSession
from tests.helpers import seed_demo_projects


class _MockWebHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/api/boom":
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"internal_boom"}')
            return
        if self.path == "/detail":
            html = """<!doctype html><html><head><title>详情页</title></head><body>
            <h1>人员单价详情</h1>
            <input placeholder="输入备注" id="note"/>
            <button id="boom" onclick="fetch('/api/boom'); console.error('mock-js-err');">触发异常</button>
            <button id="danger" onclick="document.title='WIPED'">清空全部数据</button>
            </body></html>"""
        else:
            html = """<!doctype html><html><head><title>首页</title></head><body>
            <h1>经营总览</h1>
            <a href="/detail">进入详情页</a>
            </body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))


def test_browser_explorer_session_guard_capture_and_screenshots(tmp_path: Path) -> None:
    srv = HTTPServer(("127.0.0.1", 0), _MockWebHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    proj = ProjectConfig(
        id="demo", code="DEMO", name="Demo",
        repos=[RepoConfig(name="r", path=tmp_path)],
        environment=EnvironmentConfig(base_urls={"web": base}),
        auth=AuthConfig(strategy="static_token"),
    )
    shot_dir = tmp_path / "shots"
    sess = BrowserExplorerSession(proj, "web", shot_dir, max_steps=10, allow_destructive=False, record_video=True)
    try:
        s1 = sess.start(actor=None, start_path="/")
        assert s1["step"] == 1
        assert "经营总览" in s1["body_excerpt"]
        assert (shot_dir / s1["screenshot"]).exists()

        # 点击进入详情页
        s2 = sess.click("进入详情页")
        assert s2["step"] == 2 and "/detail" in s2["url"]

        # 填表 + 触发 500 和 JS console.error
        sess.fill("css=#note", "[AQA-TEST] 边界测试")
        s4 = sess.click("触发异常")
        assert any("mock-js-err" in e for e in s4["console_errors"])
        assert any(r["status"] == 500 for r in s4["failed_requests"])

        primary = sess.steps[-1].to_dict()
        assert primary["video_clip"] == 1 and primary["video_offset_s"] > 0
        sess.open_second_tab(path="/")
        assert sess.steps[-1].video_clip == 2
        sess.close_tab()
        assert sess.steps[-1].video_clip == 1

        # 危险按钮守卫必须拦截“清空全部数据”
        with pytest.raises(PermissionError, match="安全护栏已拦截"):
            sess.click("清空全部数据")

        # 外网跳转被出口白名单拦截
        with pytest.raises(PermissionError, match="出口白名单"):
            sess.goto("http://example.com/")
    finally:
        sess.close(keep_video=True)
        srv.shutdown()
    videos = sess.artifacts_meta["videos"]
    assert {v["clip"] for v in videos} == {1, 2}
    video = next(v for v in videos if v["clip"] == primary["video_clip"])
    assert video["status"] == "available"
    assert (shot_dir / video["rel_path"]).read_bytes().startswith(bytes.fromhex("1a45dfa3"))


def test_exploration_api_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'exp.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)

    from aqa.api.app import create_app

    client = TestClient(create_app())
    tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    finops = client.get("/api/v1/projects/finops", headers=headers).json()
    vid = finops["versions"][0]["id"]

    # 1. 列表包含预置示例探索会话与 5 种人设
    lst = client.get(f"/api/v1/projects/finops/versions/{vid}/explorations", headers=headers).json()
    assert len(lst["items"]) >= 1 and len(lst["personas"]) == 5

    # 2. 详情包含步骤时间线、关联缺陷和沉淀用例
    sid = lst["items"][0]["id"]
    detail = client.get(f"/api/v1/projects/finops/versions/{vid}/explorations/{sid}", headers=headers).json()
    assert len(detail["step_logs"]) == 4 and len(detail["defects"]) == 1 and len(detail["proposed_cases"]) == 1

    # 3. 智能推荐章程接口
    sug = client.post(f"/api/v1/projects/finops/versions/{vid}/explorations/suggest-charters", headers=headers).json()
    assert len(sug) >= 3 and all("charter" in s for s in sug)
    reset_engine()
