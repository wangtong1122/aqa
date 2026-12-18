"""一键项目全自动 AI 测试流水线（full_auto）端到端与契约集成测试。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

import aqa.api.routers.projects as projects_router
from aqa import workflows
from aqa.agent import runner as runner_mod
from aqa.agent.runner import AgentResult, AgentTask
from aqa.config import RuntimeSettings, load_models
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    ExplorationSessionRow,
    ProjectAccountRow,
    ProjectRepoRow,
    ProjectRow,
    SurfaceContractRow,
    VersionRow,
)
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.db.tables import TestReportRow as ReportRow
from aqa.db.tables import TestResultRow as ResultRow
from aqa.db.tables import TestReviewRow as ReviewRow
from aqa.db.tables import TestRunRow as RunRow
from aqa.db.tables import TestScriptRow as ScriptRow
from aqa.sandbox_driver import DockerSandboxDriver, SandboxConfig, TaskLaunchSpec, reset_sandbox_driver
from aqa.sandbox_driver.dispatcher import execute_task_in_process
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store
from tests.helpers import seed_demo_projects

# ---------------------------------------------------------------- Helpers


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_sample_fastapi_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "AQA Tester")
    _git(repo, "config", "user.email", "tester@aqa.local")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "orders_api.py").write_text(
        (
            "from fastapi import APIRouter\n\n"
            "router = APIRouter(prefix='/api')\n\n"
            "@router.get('/orders')\n"
            "def list_orders():\n"
            "    return {'items': []}\n\n"
            "@router.post('/orders')\n"
            "def create_order():\n"
            "    return {'id': 1, 'status': 'created'}\n\n"
            "@router.get('/admin/audit')\n"
            "def admin_audit():\n"
            "    return {'audit': 'secret'}\n"
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: add orders and admin audit routes")


def _write_models_yaml(cfg_dir: Path, *, design_model: str = "glm-5.1") -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    models_data: dict[str, Any] = {
        "proxy": {"host": "127.0.0.1", "port": 8790, "allow_unauthenticated": True},
        "providers": {"local-openai": {"type": "openai"}},
        "models": {
            "glm-5.1": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "GLM-5.1",
                "enable_thinking": False,
                "supports_vision": False,
            },
            "design-pro": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "Design-Pro",
                "enable_thinking": False,
                "supports_vision": False,
            },
        },
        "routes": {
            "default": "glm-5.1",
            "case_design": design_model,
            "case_review": "glm-5.1",
            "script_generation": "glm-5.1",
        },
    }
    path = cfg_dir / "models.yaml"
    path.write_text(yaml.safe_dump(models_data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seed_demo: bool = True,
    design_model: str = "glm-5.1",
) -> Path:
    secret_key = generate_master_key()
    cfg_dir = tmp_path / "config"
    _write_models_yaml(cfg_dir, design_model=design_model)
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'autopilot.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", secret_key)
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    load_models.cache_clear()
    reset_sandbox_driver()
    reset_engine()
    init_db()
    if seed_demo:
        with session_scope() as db:
            seed_demo_projects(db)
    return cfg_dir


def _cleanup_env() -> None:
    reset_sandbox_driver()
    reset_engine()
    load_models.cache_clear()


# ---------------------------------------------------------------- 1. API Pre-flight, Version, Concurrency & Scope


def test_autopilot_api_preflight_version_resolution_concurrency_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch, seed_demo=True)
    dispatched: list[str] = []

    async def _fake_dispatch(task_id: str) -> None:
        dispatched.append(task_id)

    monkeypatch.setattr(projects_router, "dispatch_task", _fake_dispatch)

    try:
        repo_dir = tmp_path / "order-svc"
        _init_sample_fastapi_repo(repo_dir)

        with session_scope() as db:
            # 1) 空项目：0 仓库、0 入口、0 数据库、0 知识库、0 需求、空简介
            db.add(ProjectRow(id="emptyproj", code="EMP", name="空白项目", description=""))
            # 2) 有代码仓但无 VersionRow 的项目
            db.add(ProjectRow(id="noverproj", code="NOV", name="无版本项目", description=""))
            db.flush()
            db.add(
                ProjectRepoRow(
                    project_id="noverproj",
                    name="order-svc",
                    repo_type="backend",
                    local_path=str(repo_dir),
                )
            )

        from aqa.api.app import create_app

        client = TestClient(create_app())
        tok = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        # 1) 空项目触发 autopilot -> HTTP 400 + 中文指引
        r_empty = client.post("/api/v1/projects/emptyproj/autopilot", headers=headers, json={})
        assert r_empty.status_code == 400, r_empty.text
        detail_msg = r_empty.json().get("detail", "")
        assert "项目信息不足" in detail_msg and "请至少配置" in detail_msg
        assert dispatched == []

        # 2) 指定不存在的 version_id -> HTTP 404
        r_bad_ver = client.post(
            "/api/v1/projects/noverproj/autopilot",
            headers=headers,
            json={"version_id": "nonexistent-ver"},
        )
        assert r_bad_ver.status_code == 404

        # 3) 有仓库但无可用子版本 -> 返回 HTTP 400 提示先新建子版本
        r_no_sub = client.post("/api/v1/projects/noverproj/autopilot", headers=headers, json={})
        assert r_no_sub.status_code == 400, r_no_sub.text
        assert "子版本" in r_no_sub.json().get("detail", "")
        assert dispatched == []

        # 3b) 创建子版本 v1.0.0 后，留空 version_id 自动选用该活跃子版本并启动 full_auto 任务
        r_ver = client.post("/api/v1/projects/noverproj/versions", headers=headers, json={"name": "v1.0.0"})
        assert r_ver.status_code == 200, r_ver.text
        r_ok = client.post("/api/v1/projects/noverproj/autopilot", headers=headers, json={})
        assert r_ok.status_code == 200, r_ok.text
        body1 = r_ok.json()
        assert body1["project_id"] == "noverproj"
        assert body1["version_name"] == "v1.0.0"
        assert body1["status"] == "running"
        assert len(dispatched) == 1 and dispatched[0] == body1["task_id"]

        with session_scope() as db:
            vers = db.scalars(
                select(VersionRow).where(VersionRow.project_id == "noverproj", VersionRow.is_baseline.is_(False))
            ).all()
            assert len(vers) == 1
            assert vers[0].id == body1["version_id"] and vers[0].name == "v1.0.0"
            t1 = db.get(AgentTaskRow, body1["task_id"])
            assert t1 is not None and t1.workflow == "full_auto" and t1.status == "running"

        # 4) 并发保护：存在 running 的 full_auto 任务时，force=False 返回 409，force=True 成功启动
        r_dup = client.post(
            "/api/v1/projects/noverproj/autopilot", headers=headers, json={"force": False}
        )
        assert r_dup.status_code == 409, r_dup.text
        assert "正在运行" in r_dup.json().get("detail", "")

        r_force = client.post(
            "/api/v1/projects/noverproj/autopilot", headers=headers, json={"force": True}
        )
        assert r_force.status_code == 200, r_force.text
        body2 = r_force.json()
        assert body2["task_id"] != body1["task_id"]
        assert body2["version_id"] == body1["version_id"]
        assert len(dispatched) == 2

        # 5) scope=autopilot 过滤与版本可选行为 & 清理接口
        with session_scope() as db:
            other_ver = VersionRow(project_id="noverproj", name="v2.0.0", status="active")
            db.add(other_ver)
            db.flush()
            other_vid = other_ver.id
            done_auto = AgentTaskRow(
                project_id="noverproj",
                version_id=body1["version_id"],
                workflow="full_auto",
                status="completed",
                created_by="admin",
            )
            non_auto_rows = [
                AgentTaskRow(
                    project_id="noverproj",
                    version_id=body1["version_id"],
                    workflow="rule_extraction",
                    status="completed",
                    created_by="admin",
                ),
                AgentTaskRow(
                    project_id="noverproj",
                    version_id=body1["version_id"],
                    workflow="case_design",
                    status="completed",
                    created_by="admin",
                ),
                AgentTaskRow(
                    project_id="noverproj",
                    version_id=other_vid,
                    workflow="exploration",
                    status="completed",
                    created_by="admin",
                ),
            ]
            db.add_all([done_auto, *non_auto_rows])
            db.flush()
            done_auto_id = done_auto.id

        r_scope = client.get(
            "/api/v1/tasks",
            params={"project_id": "noverproj", "scope": "autopilot"},
            headers=headers,
        )
        assert r_scope.status_code == 200, r_scope.text
        scoped_tasks = r_scope.json()
        assert len(scoped_tasks) == 3
        assert all(t["workflow"] == "full_auto" for t in scoped_tasks)
        assert {t["id"] for t in scoped_tasks} == {body1["task_id"], body2["task_id"], done_auto_id}

        # 即使传了另一个 version_id，scope=autopilot 仍返回项目级全部 full_auto 任务
        r_scope_ver = client.get(
            "/api/v1/tasks",
            params={"project_id": "noverproj", "version_id": other_vid, "scope": "autopilot"},
            headers=headers,
        )
        assert r_scope_ver.status_code == 200
        assert len(r_scope_ver.json()) == 3

        # cleanup scope=autopilot 仅清理已结束的 full_auto 任务，不影响运行中任务或其他工作流
        r_clean = client.post(
            "/api/v1/tasks/cleanup",
            headers=headers,
            json={"project_id": "noverproj", "version_id": other_vid, "scope": "autopilot"},
        )
        assert r_clean.status_code == 200
        assert r_clean.json()["deleted_count"] == 1
        with session_scope() as db:
            assert db.get(AgentTaskRow, done_auto_id) is None
            remaining_other = db.scalars(
                select(AgentTaskRow).where(
                    AgentTaskRow.project_id == "noverproj",
                    AgentTaskRow.workflow != "full_auto",
                )
            ).all()
            assert len(remaining_other) == 3
    finally:
        _cleanup_env()


# ---------------------------------------------------------------- 2. Full 7-stage E2E (Autonomous Mode)


async def test_full_auto_pipeline_seven_stages_autonomous_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch, seed_demo=False)
    monkeypatch.setenv("AQA_SCRIPT_IDEMPOTENCY_RUNS", "2")
    monkeypatch.setenv("AQA_REPRO_TIMES", "1")

    # 本地假被测服务：同时服务 Web HTML 页面（供 Playwright 真实探索）与 JSON API（供脚本双跑幂等 + 沙箱执行）
    server_state = {"orders_created": 0}

    class _SutHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _write_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            if self.path == "/api/orders":
                self._write_json(200, {"items": [{"id": 101, "title": "演示订单"}]})
                return
            if self.path == "/api/admin/audit":
                if "tok-admin" in auth:
                    self._write_json(200, {"audit": "ok"})
                else:
                    self._write_json(403, {"error": "forbidden"})
                return
            if self.path == "/orders":
                html = (
                    "<!doctype html><html><head><title>订单中心</title></head><body>"
                    "<h1>订单管理列表</h1>"
                    "<p>演示订单 #101</p>"
                    "<a href='/'>返回首页</a>"
                    "</body></html>"
                ).encode()
            else:
                html = (
                    "<!doctype html><html><head><title>系统首页</title></head><body>"
                    "<h1>全自动测试靶场</h1>"
                    "<a href='/orders'>进入订单列表</a>"
                    "</body></html>"
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self) -> None:
            if self.path == "/api/orders":
                server_state["orders_created"] += 1
                self._write_json(201, {"id": server_state["orders_created"], "status": "created"})
                return
            self._write_json(404, {"error": "not_found"})

        def do_DELETE(self) -> None:
            if self.path == "/api/orders/reset":
                server_state["orders_created"] = 0
                self._write_json(200, {"reset": True})
                return
            self._write_json(404, {"error": "not_found"})

    srv = HTTPServer(("127.0.0.1", 0), _SutHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        repo = tmp_path / "auto-repo"
        _init_sample_fastapi_repo(repo)

        with session_scope() as db:
            proj = ProjectRow(
                id="autoproj",
                code="AUTO",
                name="全自动靶场项目",
                description="用于验证 7 阶段全自动 AI 测试闭环",
                allowed_hosts=["127.0.0.1"],
                default_auth={
                    "strategy": "static_token",
                    "options": {"header_name": "Authorization", "scheme": "Bearer "},
                },
            )
            db.add(proj)
            db.flush()
            db.add(
                ProjectRepoRow(
                    project_id="autoproj",
                    name="backend-be",
                    repo_type="backend",
                    local_path=str(repo),
                )
            )
            db.add_all(
                [
                    AppSurfaceRow(
                        project_id="autoproj", code="web", name="Web 端", kind="web", base_url=base_url
                    ),
                    AppSurfaceRow(
                        project_id="autoproj", code="api", name="API 网关", kind="api", base_url=base_url
                    ),
                ]
            )
            db.add_all(
                [
                    ProjectAccountRow(
                        project_id="autoproj",
                        alias="admin_a",
                        role="ADMIN",
                        credentials_encrypted={"token": encrypt_value("tok-admin")},
                    ),
                    ProjectAccountRow(
                        project_id="autoproj",
                        alias="emp_b",
                        role="USER",
                        credentials_encrypted={"token": encrypt_value("tok-emp")},
                    ),
                ]
            )
            # 故意不创建 RequirementRow 与 VersionRow，验证自主全量模式与版本自动兜底
            master_task = AgentTaskRow(
                project_id="autoproj",
                version_id=None,
                workflow="full_auto",
                status="running",
                created_by="admin",
            )
            db.add(master_task)
            db.flush()
            master_task_id = master_task.id

        review_call_count = 0
        observed_workflows: list[str] = []

        async def _fake_run_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            nonlocal review_call_count
            observed_workflows.append(task.workflow)
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}

            if task.workflow == "rule_extraction":
                r_rules = await tools["save_business_rules"](
                    {
                        "rules": [
                            {
                                "title": "普通员工禁止访问管理员审计接口",
                                "module": "权限管理",
                                "surface_code": "api",
                                "category": "permission",
                                "content": "非 ADMIN 角色调用 GET /api/admin/audit 必须返回 403。",
                                "trace": {
                                    "code_refs": ["backend-be:src/orders_api.py:13"],
                                    "api_endpoints": ["GET /api/admin/audit"],
                                },
                            },
                            {
                                "title": "订单创建需返回 201 且可清理恢复",
                                "module": "订单管理",
                                "surface_code": "api",
                                "category": "business",
                                "content": "POST /api/orders 创建成功返回 201，DELETE /api/orders/reset 清空。",
                                "trace": {
                                    "code_refs": ["backend-be:src/orders_api.py:9"],
                                    "api_endpoints": ["POST /api/orders"],
                                },
                            },
                        ]
                    }
                )
                assert not r_rules.get("is_error"), r_rules
                r_contracts = await tools["save_surface_contracts"](
                    {
                        "contracts": [
                            {
                                "name": "Web 与 API 订单契约",
                                "source_surface": "web",
                                "target_surface": "api",
                                "shared_apis": ["GET /api/orders", "POST /api/orders"],
                                "shared_tables": [],
                                "description": "Web 订单页展示来自 API 网关的订单列表。",
                            }
                        ]
                    }
                )
                assert not r_contracts.get("is_error"), r_contracts
                return AgentResult(
                    task_id=task.task_id,
                    status="completed",
                    model="glm-5.1",
                    num_turns=2,
                    duration_ms=200,
                    duration_api_ms=150,
                    total_cost_usd=0.002,
                    usage={"input_tokens": 200, "output_tokens": 80},
                    tool_calls={"save_business_rules": 1, "save_surface_contracts": 1},
                    result_text="已提炼 2 条业务规则与 1 条多端契约",
                    context_manifest=manifest,
                )

            if task.workflow == "case_design":
                assert "基于项目已录入的代码库" in task.prompt
                r_cases = await tools["save_test_cases"](
                    {
                        "test_cases": [
                            {
                                "title": "创建订单成功返回 201 并可幂等清理",
                                "module": "订单管理",
                                "dimension": "functional",
                                "priority": "P0",
                                "kinds": ["api"],
                                "surfaces": ["api"],
                                "actor": "admin_a",
                                "steps": ["POST /api/orders"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回状态码 201", "key_values": ["201"]}
                                ],
                                "trace": {"code_refs": ["backend-be:src/orders_api.py:9"]},
                            },
                            {
                                "title": "普通用户访问管理员审计接口被 403 拒绝",
                                "module": "权限管理",
                                "dimension": "security",
                                "priority": "P0",
                                "kinds": ["api", "permission"],
                                "surfaces": ["api"],
                                "actor": "emp_b",
                                "steps": ["GET /api/admin/audit"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回状态码 403", "key_values": ["403"]}
                                ],
                                "trace": {"code_refs": ["backend-be:src/orders_api.py:13"]},
                            },
                            {
                                "title": "订单列表接口参数边界返回 200",
                                "module": "订单管理",
                                "dimension": "unit",
                                "priority": "P1",
                                "kinds": ["api"],
                                "surfaces": ["api"],
                                "actor": "admin_a",
                                "steps": ["GET /api/orders"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回状态码 200", "key_values": ["200"]}
                                ],
                                "trace": {"code_refs": ["backend-be:src/orders_api.py:5"]},
                            },
                            {
                                "title": "Web 首页与订单列表交互文案校验",
                                "module": "订单展示",
                                "dimension": "ux",
                                "priority": "P2",
                                "kinds": ["api"],
                                "surfaces": ["web"],
                                "actor": "emp_b",
                                "steps": ["GET /api/orders"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回 200 且含订单列表", "key_values": ["200"]}
                                ],
                                "trace": {"code_refs": ["backend-be:src/orders_api.py:5"]},
                            },
                            {
                                "title": "待淘汰冗余草稿用例",
                                "module": "冗余",
                                "dimension": "functional",
                                "priority": "P3",
                                "kinds": ["api"],
                                "surfaces": ["api"],
                                "actor": "admin_a",
                                "steps": ["GET /api/orders"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}
                                ],
                                "trace": {"code_refs": ["backend-be:src/orders_api.py:5"]},
                            },
                        ]
                    }
                )
                assert not r_cases.get("is_error"), r_cases
                return AgentResult(
                    task_id=task.task_id,
                    status="completed",
                    model="glm-5.1",
                    num_turns=3,
                    duration_ms=300,
                    duration_api_ms=220,
                    total_cost_usd=0.003,
                    usage={"input_tokens": 300, "output_tokens": 120},
                    tool_calls={"save_test_cases": 1},
                    result_text="已设计 5 条初始用例",
                    context_manifest=manifest,
                )

            if task.workflow == "case_review":
                review_call_count += 1
                rev_input = json.loads((work / ".aqa-context" / "review_input.json").read_text(encoding="utf-8"))
                cases_in = rev_input["cases"]
                if review_call_count == 1:
                    # Stage 3 红蓝对抗 Critic：补漏 1 条 integration 维度 P1 用例
                    sub_res = await tools["submit_review"](
                        {
                            "summary": "红蓝对抗 Critic 补充跨端集成用例",
                            "items": [
                                {"test_case_id": c["id"], "verdict": "pass", "issues": []}
                                for c in cases_in
                            ],
                            "missing_scenarios": [
                                {
                                    "title": "管理员跨端读取订单与审计接口联动校验",
                                    "module": "跨端集成",
                                    "dimension": "integration",
                                    "priority": "P1",
                                    "kinds": ["api"],
                                    "surfaces": ["web", "api"],
                                    "actor": "admin_a",
                                    "steps": ["GET /api/admin/audit"],
                                    "expectations": [
                                        {"id": "E1", "check": "api", "text": "管理员返回 200", "key_values": ["200"]}
                                    ],
                                    "trace": {"code_refs": ["backend-be:src/orders_api.py:13"]},
                                }
                            ],
                        }
                    )
                    assert not sub_res.get("is_error"), sub_res
                else:
                    # Stage 4 全版本综合评审：淘汰冗余 P3 用例，其余全部通过
                    items_out = []
                    for c in cases_in:
                        if c["priority"] == "P3":
                            items_out.append(
                                {
                                    "test_case_id": c["id"],
                                    "verdict": "reject",
                                    "issues": ["冗余低价值用例"],
                                }
                            )
                        else:
                            items_out.append({"test_case_id": c["id"], "verdict": "pass", "issues": []})
                    sub_res = await tools["submit_review"](
                        {"summary": "全版本综合评审完成，淘汰 1 条冗余用例", "items": items_out}
                    )
                    assert not sub_res.get("is_error"), sub_res
                return AgentResult(
                    task_id=task.task_id,
                    status="completed",
                    model="glm-5.1",
                    num_turns=2,
                    duration_ms=180,
                    duration_api_ms=120,
                    total_cost_usd=0.0015,
                    usage={"input_tokens": 180, "output_tokens": 70},
                    tool_calls={"submit_review": 1},
                    result_text="评审完成",
                    context_manifest=manifest,
                )

            if task.workflow == "script_generation":
                tc_meta = json.loads((work / ".aqa-context" / "target_case.json").read_text(encoding="utf-8"))
                code = tc_meta["code"]
                fn_name = f"test_{code.lower().replace('-', '_')}"
                actor = tc_meta.get("actor") or "admin_a"
                dim = tc_meta.get("dimension") or "functional"
                if dim == "functional":
                    src = (
                        "from aqa.runtime import check\n"
                        f'TEST_POINT_ID = "{code}"\n'
                        f"def {fn_name}(aqa, api):\n"
                        f'    aqa.register_cleanup(lambda: api("{actor}").delete("/api/orders/reset"), "重置订单")\n'
                        f'    r = api("{actor}").post("/api/orders")\n'
                        '    check("E1", r.status_code, "==", 201)\n'
                    )
                elif dim == "security":
                    src = (
                        "from aqa.runtime import check\n"
                        f'TEST_POINT_ID = "{code}"\n'
                        f"def {fn_name}(api):\n"
                        f'    r = api("{actor}").get("/api/admin/audit")\n'
                        '    check("E1", r.status_code, "==", 403)\n'
                    )
                elif dim == "integration":
                    src = (
                        "from aqa.runtime import check\n"
                        f'TEST_POINT_ID = "{code}"\n'
                        f"def {fn_name}(api):\n"
                        f'    r = api("{actor}").get("/api/admin/audit")\n'
                        '    check("E1", r.status_code, "==", 200)\n'
                    )
                else:
                    src = (
                        "from aqa.runtime import check\n"
                        f'TEST_POINT_ID = "{code}"\n'
                        f"def {fn_name}(api):\n"
                        f'    r = api("{actor}").get("/api/orders")\n'
                        '    check("E1", r.status_code, "==", 200)\n'
                    )
                r_save = await tools["save_verified_script"]({"source_code": src, "verdict": "passed"})
                assert not r_save.get("is_error"), r_save
                return AgentResult(
                    task_id=task.task_id,
                    status="completed",
                    model="glm-5.1",
                    num_turns=2,
                    duration_ms=250,
                    duration_api_ms=160,
                    total_cost_usd=0.002,
                    usage={"input_tokens": 220, "output_tokens": 90},
                    tool_calls={"save_verified_script": 1},
                    result_text=f"{code} 脚本验证通过",
                    context_manifest=manifest,
                )

            if task.workflow == "exploration":
                snap = await tools["browser_snapshot"]({})
                assert not snap.get("is_error"), snap
                click_res = await tools["browser_click"]({"target": "进入订单列表", "purpose": "核对订单", "expected": "显示列表"})
                assert not click_res.get("is_error"), click_res
                return AgentResult(
                    task_id=task.task_id,
                    status="completed",
                    model="glm-5.1",
                    num_turns=2,
                    duration_ms=240,
                    duration_api_ms=140,
                    total_cost_usd=0.0018,
                    usage={"input_tokens": 190, "output_tokens": 60},
                    tool_calls={"browser_snapshot": 1, "browser_click": 1},
                    result_text="已完成页面灰盒探索，未发现 5xx/JS 报错",
                    context_manifest=manifest,
                )

            raise AssertionError(f"未预期的 workflow: {task.workflow}")

        monkeypatch.setattr(runner_mod, "run_agent", _fake_run_agent)

        live_q = workflows.event_bus.subscribe(f"task:{master_task_id}")
        try:
            await workflows.run_full_auto_pipeline(
                master_task_id,
                "autoproj",
                "",
                {
                    "dimensions": ["functional", "ux", "unit", "security", "integration"],
                    "target_cases": 5,
                    "script_kind": "executable",
                    "run_rule_extraction": True,
                    "run_case_review": True,
                    "run_script_and_execute": True,
                    "run_exploration": True,
                    "exploration_personas": ["security_auditor", "ux_inspector"],
                    "exploration_max_steps": 10,
                    "generate_report": True,
                    "created_by": "admin",
                },
                None,
            )
        finally:
            workflows.event_bus.unsubscribe(f"task:{master_task_id}", live_q)

        live_events: list[dict[str, Any]] = []
        while not live_q.empty():
            live_events.append(live_q.get_nowait())

        # 1) 验证 SSE 实时流：done 仅在最后出现 1 次（子任务绝不提前关闭主流），含 autopilot_stage & report_generated
        done_indices = [i for i, ev in enumerate(live_events) if ev.get("type") == "done"]
        assert done_indices == [len(live_events) - 1], f"done 事件位置异常: {done_indices}"
        stage_events = [ev for ev in live_events if ev.get("type") == "autopilot_stage"]
        seen_stage_keys = [ev["data"]["stage"] for ev in stage_events]
        for expected_key in (
            "context_warmup",
            "rule_extraction",
            "case_design",
            "case_review_and_lock",
            "script_generation",
            "test_execution",
            "exploration_and_report",
        ):
            assert expected_key in seen_stage_keys
        forwarded_child_events = [
            ev for ev in live_events if isinstance(ev.get("data"), dict) and ev["data"].get("child_task_id")
        ]
        assert len(forwarded_child_events) >= 6
        assert all(ev["data"].get("autopilot_stage") for ev in forwarded_child_events)

        report_events = [ev for ev in live_events if ev.get("type") == "report_generated"]
        assert len(report_events) == 1
        assert report_events[0]["data"]["report_id"]
        assert report_events[0]["data"]["gate_decision"] in ("ALLOW", "WARN", "BLOCK")

        # 2) 验证主任务状态、7 阶段结果、聚合遥测与各阶段数据库真实落库产物
        with session_scope() as db:
            m_row = db.get(AgentTaskRow, master_task_id)
            assert m_row is not None
            assert m_row.status == "completed", m_row.error
            res = m_row.result
            assert len(res["stages"]) == 7
            assert [s["key"] for s in res["stages"]] == [
                "context_warmup",
                "rule_extraction",
                "case_design",
                "case_review_and_lock",
                "script_generation",
                "test_execution",
                "exploration_and_report",
            ]
            assert all(s["status"] == "completed" for s in res["stages"]), res["stages"]
            assert res["stages"][0]["metrics"]["backend_apis"] >= 3

            # 自动创建的版本 v1.0.0
            ver = db.get(VersionRow, res["version_id"])
            assert ver is not None and ver.name == "v1.0.0"

            # Stage 2: BusinessRuleRow + SurfaceContractRow
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == "autoproj")).all()
            contracts = db.scalars(
                select(SurfaceContractRow).where(SurfaceContractRow.project_id == "autoproj")
            ).all()
            assert len(rules) == 2
            assert len(contracts) == 1

            # Stage 3 & Stage 4: 5 维用例 + 红蓝对抗 Critic + 综合评审 + 自动锁定与 P0/P1 回归池
            reviews = db.scalars(select(ReviewRow).where(ReviewRow.project_id == "autoproj")).all()
            assert len(reviews) == 2

            all_cases = db.scalars(
                select(CaseRow).where(
                    CaseRow.project_id == "autoproj",
                    CaseRow.version_id == ver.id,
                )
            ).all()
            assert len(all_cases) == 6
            approved_cases = [c for c in all_cases if c.status == "approved"]
            rejected_cases = [c for c in all_cases if c.status == "rejected"]
            assert len(approved_cases) == 5
            assert len(rejected_cases) == 1 and rejected_cases[0].priority == "P3"
            assert {c.dimension for c in approved_cases} == {
                "functional",
                "ux",
                "unit",
                "security",
                "integration",
            }
            for tc in approved_cases:
                assert tc.locked_hash, f"{tc.code} 应生成 locked_hash"
                if tc.priority in ("P0", "P1"):
                    assert tc.in_regression is True
                else:
                    assert tc.in_regression is False

            # Stage 5: TestScriptRow
            scripts = db.scalars(
                select(ScriptRow).where(ScriptRow.test_case_id.in_([c.id for c in approved_cases]))
            ).all()
            assert len(scripts) == 5
            assert all(s.verification_status == "passed" for s in scripts)

            # Stage 6: TestRunRow + TestResultRow
            assert res["run_id"]
            run_row = db.get(RunRow, res["run_id"])
            assert run_row is not None and run_row.status == "completed"
            results = db.scalars(select(ResultRow).where(ResultRow.run_id == run_row.id)).all()
            assert run_row.summary.get("passed") == 5, (
                f"summary={run_row.summary}, scope={run_row.scope}, "
                f"scripts={[(s.filename, s.test_case_id) for s in scripts]}, "
                f"results={[(r.test_case_code, r.outcome) for r in results]}"
            )
            assert len(results) == 5
            assert all(r.outcome == "passed" for r in results)

            # Stage 7a: ExplorationSessionRow (2 人设，security_auditor 自动选用低权账号 emp_b)
            exp_sessions = db.scalars(
                select(ExplorationSessionRow).where(ExplorationSessionRow.project_id == "autoproj")
            ).all()
            assert len(exp_sessions) == 2
            assert len(res["exploration_session_ids"]) == 2
            by_persona = {es.persona: es for es in exp_sessions}
            assert set(by_persona) == {"security_auditor", "ux_inspector"}
            assert by_persona["security_auditor"].actor == "emp_b"
            assert by_persona["ux_inspector"].actor == "admin_a"
            assert all(es.status == "completed" and es.steps_executed >= 2 for es in exp_sessions)
            assert all(es.step_logs[-1]["review"]["purpose"] == "核对订单" for es in exp_sessions)
            assert res["scope_completion"]["planned"] > 0

            # Stage 7b: TestReportRow
            assert res["report_id"]
            rep = db.get(ReportRow, res["report_id"])
            assert rep is not None
            assert rep.project_id == "autoproj" and rep.version_id == ver.id
            assert rep.content_md.strip() and rep.content_html.strip()

            # 子 AgentTaskRow 完整独立落库
            child_rows = db.scalars(
                select(AgentTaskRow).where(AgentTaskRow.id.in_(res["child_task_ids"]))
            ).all()
            child_workflows = {r.workflow for r in child_rows}
            assert child_workflows == {
                "rule_extraction",
                "case_design",
                "case_review",
                "script_generation",
                "test_execution",
                "exploration",
            }
            assert all((r.payload or {}).get("parent_task_id") == master_task_id for r in child_rows)

            # 聚合遥测 agent_telemetry
            tel = res["agent_telemetry"]
            assert tel["total_turns"] > 0
            assert tel["total_tokens"] > 0
            assert tel["total_cost_usd"] is not None and tel["total_cost_usd"] > 0
            assert tel["total_tool_calls"] >= 5
            assert len(tel["sub_agents"]) >= 6
            assert tel["context_manifest"] is not None
    finally:
        srv.shutdown()
        _cleanup_env()


# ---------------------------------------------------------------- 3. Repo-only project skips exploration cleanly


@pytest.mark.parametrize("defer_review", [False, True])
async def test_full_auto_pipeline_repo_only_skips_exploration_and_generates_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defer_review: bool
) -> None:
    _setup_env(tmp_path, monkeypatch, seed_demo=False)
    try:
        repo = tmp_path / "repo-only"
        _init_sample_fastapi_repo(repo)

        with session_scope() as db:
            proj = ProjectRow(id="repoonly", code="RO", name="纯代码库项目", description="仅配置本地代码仓库")
            db.add(proj)
            db.flush()
            ver = VersionRow(project_id="repoonly", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            db.add(ProjectRepoRow(project_id="repoonly", name="core-be", repo_type="backend", local_path=str(repo)))
            master_task = AgentTaskRow(
                project_id="repoonly",
                version_id=ver.id,
                workflow="full_auto",
                status="running",
                created_by="admin",
            )
            db.add(master_task)
            db.flush()
            master_task_id, vid = master_task.id, ver.id

        review_calls = []

        async def _fake_repo_only_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}

            if task.workflow == "case_design":
                r = await tools["save_test_cases"](
                    {
                        "test_cases": [
                            {
                                "title": "纯代码库订单接口单元测试用例",
                                "module": "订单管理",
                                "dimension": "unit",
                                "priority": "P0",
                                "kinds": ["api"],
                                "actor": "",
                                "steps": ["调用 list_orders"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回空列表结构", "key_values": ["items"]}
                                ],
                                "trace": {"code_refs": ["core-be:src/orders_api.py:5"]},
                            }
                        ]
                    }
                )
                assert not r.get("is_error"), r
            elif task.workflow == "case_review":
                review_calls.append(task.task_id)
                rev_in = json.loads((work / ".aqa-context" / "review_input.json").read_text(encoding="utf-8"))
                r = await tools["submit_review"](
                    {
                        "summary": "纯代码库用例审核通过",
                        "items": [{"test_case_id": c["id"], "verdict": "pass", "issues": []} for c in rev_in["cases"]],
                    }
                )
                assert not r.get("is_error"), r
            else:
                raise AssertionError(f"纯代码库场景不应触发未启用/无入口的 workflow: {task.workflow}")

            return AgentResult(
                task_id=task.task_id,
                status="completed",
                model="glm-5.1",
                num_turns=1,
                usage={"input_tokens": 100, "output_tokens": 40},
                context_manifest=manifest,
            )

        monkeypatch.setattr(runner_mod, "run_agent", _fake_repo_only_agent)

        live_q = workflows.event_bus.subscribe(f"task:{master_task_id}")
        try:
            await workflows.run_full_auto_pipeline(
                master_task_id,
                "repoonly",
                vid,
                {
                    "run_rule_extraction": False,
                    "run_case_review": True,
                    "defer_review": defer_review,
                    "run_script_and_execute": False,
                    "run_exploration": True,
                    "generate_report": True,
                    "created_by": "admin",
                },
                None,
            )
        finally:
            workflows.event_bus.unsubscribe(f"task:{master_task_id}", live_q)

        events: list[dict[str, Any]] = []
        while not live_q.empty():
            events.append(live_q.get_nowait())
        assert any(ev.get("type") == "report_generated" for ev in events)

        with session_scope() as db:
            m_row = db.get(AgentTaskRow, master_task_id)
            assert m_row is not None and m_row.status == "completed", m_row.error
            res = m_row.result
            assert len(review_calls) == (1 if defer_review else 2)
            assert res["stages"][2]["metrics"]["review_deferred"] is defer_review
            assert res["exploration_status"] == "skipped"
            assert res["exploration_session_ids"] == []
            stage7 = res["stages"][6]
            assert stage7["key"] == "exploration_and_report"
            assert stage7["status"] == "completed"
            assert stage7["metrics"]["exploration_status"] == "skipped"
            assert "跳过" in stage7["metrics"]["exploration_note"]
            assert res["report_id"]

            rep = db.get(ReportRow, res["report_id"])
            assert rep is not None and rep.content_md.strip()
            exp_rows = db.scalars(
                select(ExplorationSessionRow).where(ExplorationSessionRow.project_id == "repoonly")
            ).all()
            assert exp_rows == []
    finally:
        _cleanup_env()


# ---------------------------------------------------------------- 4. Model fallback, Dispatcher & Docker timeout


async def test_full_auto_model_fallback_dispatcher_and_docker_timeout_scaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch, seed_demo=False, design_model="design-pro")
    try:
        # 1) load_models().model_for("full_auto") 回退到 case_design 路由并支持 override
        cfg_models = load_models()
        assert "full_auto" not in cfg_models.routes
        assert cfg_models.model_for("full_auto") == "design-pro"
        assert cfg_models.model_for("full_auto", "glm-5.1") == "glm-5.1"

        # 2) dispatcher.execute_task_in_process 正确分发 full_auto 到 run_full_auto_pipeline
        with session_scope() as db:
            db.add(ProjectRow(id="dispproj", code="DISP", name="分发测试", description="demo"))
            db.flush()
            ver = VersionRow(project_id="dispproj", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            t = AgentTaskRow(
                project_id="dispproj",
                version_id=ver.id,
                workflow="full_auto",
                status="running",
                model="glm-5.1",
                payload={"target_cases": 10, "run_exploration": False},
                created_by="admin",
            )
            db.add(t)
            db.flush()
            tid, vid = t.id, ver.id

        dispatched_calls: list[tuple[Any, ...]] = []

        async def _spy_pipeline(
            task_id: str, project_id: str, version_id: str, options: dict[str, Any], model: str | None
        ) -> None:
            dispatched_calls.append((task_id, project_id, version_id, options, model))

        monkeypatch.setattr(workflows, "run_full_auto_pipeline", _spy_pipeline)
        await execute_task_in_process(tid)
        assert len(dispatched_calls) == 1
        assert dispatched_calls[0][0] == tid
        assert dispatched_calls[0][1] == "dispproj"
        assert dispatched_calls[0][2] == vid
        assert dispatched_calls[0][3]["target_cases"] == 10
        assert dispatched_calls[0][4] == "glm-5.1"

        # 3) DockerSandboxDriver.run_task 针对 full_auto 动态放大 timeout
        (tmp_path / "skills").mkdir(exist_ok=True)
        ws = tmp_path / "ws"
        ws.mkdir(exist_ok=True)

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            stdout = _FakeStdout()
            returncode = 0

            async def wait(self) -> int:
                return 0

        async def _fake_subproc(*args: Any, **kwargs: Any) -> _FakeProc:
            return _FakeProc()

        recorded_timeouts: list[float | None] = []
        real_wait_for = asyncio.wait_for

        async def _spy_wait_for(coro: Any, timeout: float | None = None) -> Any:
            recorded_timeouts.append(timeout)
            return await real_wait_for(coro, timeout=timeout)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subproc)
        monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)
        monkeypatch.delenv("AQA_AUTOPILOT_TIMEOUT_S", raising=False)

        drv_600 = DockerSandboxDriver(
            SandboxConfig(mode="docker", image="aqa-v2-sandbox:test", timeout_s=600)
        )
        await drv_600.run_task(
            TaskLaunchSpec(task_id="t-normal", project_id="dispproj", workflow="case_design")
        )
        await drv_600.run_task(
            TaskLaunchSpec(task_id="t-auto-default", project_id="dispproj", workflow="full_auto")
        )

        monkeypatch.setenv("AQA_AUTOPILOT_TIMEOUT_S", "9600")
        await drv_600.run_task(
            TaskLaunchSpec(task_id="t-auto-env", project_id="dispproj", workflow="full_auto")
        )

        drv_12000 = DockerSandboxDriver(
            SandboxConfig(mode="docker", image="aqa-v2-sandbox:test", timeout_s=12000)
        )
        await drv_12000.run_task(
            TaskLaunchSpec(task_id="t-auto-cfg-higher", project_id="dispproj", workflow="full_auto")
        )

        assert recorded_timeouts == [600, 7200, 9600, 12000]
    finally:
        _cleanup_env()
