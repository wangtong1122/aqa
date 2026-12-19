"""在临时平台中演练正常构建 → 回归缺陷 → 修复复测。仅用固定脚本替代模型输出。"""

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from aqa.agent import runner
from aqa.api.app import create_app
from aqa.coordination.queue import claim, heartbeat
from aqa.db.seed import ensure_defaults
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.sandbox_driver.dispatcher import execute_task_in_process
from aqa.secrets import generate_master_key
from aqa.store import Store
from tests.demo_service import create_app as create_demo

ROOT = Path(__file__).resolve().parents[1]

SHOP = """
def test_checkout(api):
    client = api()
    def quote(subtotal):
        params = {"subtotal": subtotal, "shipping": 300}
        return client.get("/checkout", params=params).raise_for_status().json()

    check("E1", quote(9999)["payable"], "==", 10299)
    check("E2", quote(10001)["payable"], "==", 9301)
    exact = quote(10000)
    check("E3", exact["payable"], "==", 9300)
    check("E4", exact["discount"], "==", 1000)
"""

STOCK = """
def test_reserve(api, aqa):
    client = api()
    sku = aqa.prepare(
        lambda: client.post("/stock").raise_for_status().json()["sku"],
        lambda sku: client.delete(f"/stock/{sku}").raise_for_status(),
    )
    params = {"order": aqa.unique("order"), "quantity": 3}
    def reserve():
        return client.post(f"/stock/{sku}/reserve", params=params).raise_for_status().json()

    check("E1", reserve()["remaining"], "==", 7)
    check("E2", reserve()["remaining"], "==", 7)
"""

TICKETS = """
def test_resolve(api, aqa):
    client = api()
    ticket = aqa.prepare(
        lambda: client.post("/tickets").raise_for_status().json()["id"],
        lambda ticket: client.delete(f"/tickets/{ticket}").raise_for_status(),
    )
    def status():
        return client.get(f"/customer/{ticket}").raise_for_status().json()["status"]

    check("E1", status(), "==", "open")
    result = client.post(f"/support/{ticket}/resolve").raise_for_status().json()
    check("E2", result["status"], "==", "resolved")
    check("E3", status(), "==", "resolved")
"""


@pytest.fixture
def demo():
    app = create_demo()
    config = uvicorn.Config(app, log_config=None, access_log=False, ws="none")
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "模拟服务启动失败"
                time.sleep(0.01)
            yield app.state, address
        finally:
            server.should_exit = True
            thread.join(timeout=5)


@pytest.fixture
def platform(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_ADMIN_PASSWORD", "LocalDemo@123")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "")
    monkeypatch.setenv("AQA_REWRITE_LOCALHOST", "")
    monkeypatch.setenv("AQA_SCRIPT_IDEMPOTENCY_RUNS", "2")
    monkeypatch.setenv("AQA_REPRO_TIMES", "1")
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            ensure_defaults(db)
        with TestClient(create_app(), base_url="http://testserver/api/v1/") as client:
            auth = client.post("auth/login", json={"username": "admin", "password": "LocalDemo@123"})
            client.headers["Authorization"] = "Bearer " + auth.raise_for_status().json()["access_token"]
            client.put(
                "models",
                json={
                    "routes": {},
                    "models": {
                        "offline": {
                            "provider": "local-openai",
                            "upstream_model": "offline",
                            "upstream_url": "http://127.0.0.1:1",
                        }
                    },
                },
            ).raise_for_status()
            yield client
    finally:
        reset_engine()


def execute(client, job):
    """领取 API 提交的任务，直接调用沙箱内工作流，测试无需 Docker。"""
    tid = job["task_id"]
    assert claim(tid, 1)
    asyncio.run(execute_task_in_process(tid))
    assert not heartbeat(tid, 1)
    task = client.get(f"tasks/{tid}").raise_for_status().json()
    assert task["status"] == "completed", task["error"]
    return task["result"]


@pytest.mark.parametrize(
    "project,script,expected,failed_id,actual",
    [
        (
            "shop",
            SHOP,
            {
                "E1": ("差一分时实付", 10299),
                "E2": ("多一分时实付", 9301),
                "E3": ("刚好满额时实付", 9300),
                "E4": ("刚好满额时优惠", 1000),
            },
            "E3",
            10300,
        ),
        ("stock", STOCK, {"E1": ("首次预留后库存", 7), "E2": ("重试后库存", 7)}, "E2", 4),
        (
            "tickets",
            TICKETS,
            {
                "E1": ("客户初始状态", "open"),
                "E2": ("客服处理结果", "resolved"),
                "E3": ("客户刷新后状态", "resolved"),
            },
            "E3",
            "open",
        ),
    ],
    ids=["shop", "stock", "tickets"],
)
def test_project_lifecycle(platform, demo, monkeypatch, project, script, expected, failed_id, actual):
    state, address = demo
    prd = ROOT / "demos/files" / f"{project}.md"
    title = prd.read_text(encoding="utf-8").splitlines()[0].removeprefix("# ")
    base = f"projects/{project}"

    def post(path, **body):
        return platform.post(path, json=body).raise_for_status().json()

    def get(path, **params):
        return platform.get(path, params=params).raise_for_status().json()

    post("projects", id=project, code=project.upper(), name=title)
    post(f"{base}/surfaces", code="api", kind="api", name=title, base_url=address)
    vid = post(f"{base}/versions", name="v1.0")["id"]
    version = f"{base}/versions/{vid}"
    req = (
        platform.post(
            f"{version}/requirements/import", files={"files": (prd.name, prd.read_bytes(), "text/markdown")}
        )
        .raise_for_status()
        .json()
    )
    assert req["title"] == title and req["files"][0]["parse_status"] == "parsed"
    case = post(
        f"{version}/test-cases",
        requirement_id=req["id"],
        title=title,
        priority="P0",
        surfaces=["api"],
        steps=[req["summary"]],
        dimension="integration" if project == "tickets" else "functional",
        expectations=[
            {"id": eid, "check": "api", "text": f"{label}应为 {value}", "key_values": [str(value)]}
            for eid, (label, value) in expected.items()
        ],
    )
    cases = {"case_ids": [case["id"]]}
    approved = post(f"{version}/test-cases/approve", **cases)
    assert approved["added_to_regression"] == [case["code"]]

    async def offline_agent(task, settings):
        assert task.workflow == "script_generation"
        work = Store(project).session_dir(task.task_id) / "work"
        await task.prepare_workdir_hook(work)
        save = next(t.handler for t in task.mcp_tools if t.name == "save_verified_script")
        source = f'from aqa.runtime import check\nTEST_POINT_ID = "{case["code"]}"\n' + script
        saved = await save({"source_code": source, "verdict": "passed"})
        assert not saved.get("is_error"), saved
        return runner.AgentResult(task_id=task.task_id, status="completed", model=task.model)

    monkeypatch.setattr(runner, "run_agent", offline_agent)
    generated = execute(platform, post(f"{version}/scripts/generate", kind="regression_api", **cases))
    assert generated["scripts"][0]["verification_status"] == "passed", generated["scripts"]

    def run(job):
        execute(platform, job)
        detail = get(f"{version}/runs/{job['run_id']}")
        assert detail["status"] == "completed" and detail["summary"]["blocked"] == 0
        (result,) = detail["results"]
        assert result["test_case_id"] == case["id"]
        assert any(path.endswith("http.jsonl") for path in result["evidence"])
        assert not state.stock and not state.tickets
        if project != "shop":
            assert [item["ok"] for item in result["cleanup_results"]] == [True]
        return result

    state.broken = True
    regression = post(f"{version}/runs", kind="regression", build_id="rc1", auto_diagnose=False)
    failed = run(regression)
    assert failed["outcome"] == "failed", failed
    (failure,) = [e for e in failed["expectation_results"] if not e["passed"]]
    assert (failure["expectation_id"], failure["actual"]) == (failed_id, repr(actual))
    assert failure["expected"] == repr(expected[failed_id][1])
    (defect,) = get(f"{version}/defects")["items"]
    assert defect["test_case_id"] == case["id"] and defect["repro_count"] == defect["repro_total"] == 2
    assert defect["build_id"] == "rc1" and defect["evidence"]
    path = f"{version}/defects/{defect['id']}"
    platform.patch(path, json={"status": "open"}).raise_for_status()
    assert get(f"{base}/cockpit", version_id=vid, build_id="rc1")["gate"]["decision"] == "BLOCK"
    report = post(f"{version}/reports/generate", build_id="rc1")
    assert defect["code"] in report["content_md"]

    state.broken = False
    fixed = run(post(f"{path}/verify-fix", fix_build_id="rc2"))
    assert fixed["outcome"] == "passed" and fixed["is_valid_for_gate"]
    assert fixed["locked_hash"] == failed["locked_hash"] and fixed["script_hash"] == failed["script_hash"]
    (closed,) = get(f"{version}/defects")["items"]
    assert closed["id"] == defect["id"] and closed["status"] == "closed"
    assert closed["verified_build_id"] == "rc2" and closed["verification_status"] == "verified"
    assert get(f"{base}/cockpit", version_id=vid, build_id="rc2")["gate"]["decision"] == "ALLOW"
