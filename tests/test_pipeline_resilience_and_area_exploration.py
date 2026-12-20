"""流水线单条容错隔离、Expectation ID 归一化、Web UI E2E 双轨均衡指令与功能域分片探索单元测试。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from aqa import workflows
from aqa.agent import runner as runner_mod
from aqa.agent.runner import AgentResult, AgentTask
from aqa.config import (
    Account,
    AuthConfig,
    EnvironmentConfig,
    ProjectConfig,
    RuntimeSettings,
)
from aqa.coordination.events import recent
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectRow,
    VersionRow,
)
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.db.tables import TestResultRow as ResultRow
from aqa.db.tables import TestRunRow as RunRow
from aqa.db.tables import TestScriptRow as ScriptRow
from aqa.models import (
    Expectation,
    TestPoint,
    normalize_business_rule_code,
    normalize_expectation_id,
    normalize_test_point_id,
)
from aqa.sandbox_driver import reset_sandbox_driver
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store
from aqa.workflows import autopilot as wf_autopilot
from aqa.workflows import exploration as wf_exploration
from aqa.workflows import runtime_bridge as wf_bridge
from tests.helpers import seed_models

# ---------------------------------------------------------------- Helpers


def _setup_test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_dir = tmp_path / "config"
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
            }
        },
        "routes": {"default": "glm-5.1"},
    }
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'resilience.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_sandbox_driver()
    reset_engine()
    init_db()
    seed_models(models_data)
    return cfg_dir


def _teardown_test_env() -> None:
    reset_sandbox_driver()
    reset_engine()


# ---------------------------------------------------------------- 1. Schema ID Normalization


def test_expectation_and_domain_id_normalization() -> None:
    cases = [
        ("EXP-01", "E1"),
        ("EXP_1", "E1"),
        ("exp-2", "E2"),
        ("exp_02", "E2"),
        ("E03", "E3"),
        ("1", "E1"),
        (1, "E1"),
        ("007", "E7"),
        ("TC02-EXP-04", "E4"),
        ("EXP-A", "E1"),
        ("exp_b", "E2"),
    ]
    for raw_id, expected_id in cases:
        exp = Expectation(id=raw_id, check="api", text="返回预期状态", key_values=["200"])  # type: ignore[arg-type]
        assert exp.id == expected_id
        assert normalize_expectation_id(raw_id) == expected_id

    # 无数字但有语义字母的 ID 应确定性回退为合法 E\d+
    fallback_1 = Expectation(id="status_check", check="api", text="校验响应体")
    fallback_2 = Expectation(id="status_check", check="api", text="校验响应体")
    assert fallback_1.id == fallback_2.id
    assert fallback_1.id.startswith("E") and fallback_1.id[1:].isdigit()

    # 空值或纯符号仍必须拒绝
    for invalid_id in ("", "   ", None, "---", "???", True):
        with pytest.raises(ValidationError):
            Expectation(id=invalid_id, check="api", text="应拒绝空编号")  # type: ignore[arg-type]

    # TestPoint 轻微前缀/分隔符/位数差异自动归一化，不阻塞反序列化
    assert normalize_test_point_id("TP-DEMO-0001") == "TP-DEMO-0001"
    assert normalize_test_point_id("TC-PORTAL-01") == "TP-PORTAL-0001"
    assert normalize_test_point_id("tp_shop_app_7") == "TP-SHOPAPP-0007"
    assert normalize_test_point_id("TC-3") == "TP-CASE-0003"
    tp = TestPoint(
        id="tc-portal-12",
        project="portal",
        title="列表查询校验",
        actor="user_a",
        steps=["GET /api/items"],
        expectations=[
            {"id": "EXP-01", "check": "api", "text": "返回 HTTP 200", "key_values": ["200"]},  # type: ignore[list-item]
            {"id": "exp_02", "check": "ui", "text": "页面渲染列表项"},  # type: ignore[list-item]
        ],
    )
    assert tp.id == "TP-PORTAL-0012"
    assert [e.id for e in tp.expectations] == ["E1", "E2"]

    # BusinessRule 编号轻微前缀格式化归一化
    assert normalize_business_rule_code("BR-0001") == "BR-0001"
    assert normalize_business_rule_code("br_1") == "BR-0001"
    assert normalize_business_rule_code("RULE-02") == "BR-0002"


def test_case_to_test_point_repairs_expectations_in_memory_and_deduplicates() -> None:
    tc = CaseRow(
        id="tc-mem-1",
        code="TP-MEM-0001",
        project_id="memproj",
        version_id="v1",
        title="保存后回读校验",
        module="账户设置",
        dimension="functional",
        priority="P0",
        kinds=["ui", "api"],
        actor="user_a",
        steps=["填写表单并点击保存", "刷新页面核对字段值"],
        expectations=[
            {"id": "EXP-01", "check": "browser", "text": "刷新后字段正确回显", "key_values": ["Alice"]},
            {"id": "E1", "check": "api", "text": "重复编号自动顺延为 E2", "key_values": ["200"]},
        ],
    )
    tp = wf_bridge._case_to_test_point(tc)
    assert [e.id for e in tp.expectations] == ["E1", "E2"]
    assert tp.expectations[0].check == "ui"
    # TestCaseRow 内存中的 expectations 已同步修复为规范 E1/E2
    assert [e["id"] for e in tc.expectations] == ["E1", "E2"]
    assert workflows.expectation_hash(
        [{"id": "EXP-01", "check": "ui", "text": "刷新后字段正确回显", "key_values": ["Alice"]}]
    ) == workflows.expectation_hash(
        [{"id": "E1", "check": "ui", "text": "刷新后字段正确回显", "key_values": ["Alice"]}]
    )

    bad_non_list = CaseRow(
        id="tc-bad",
        code="TP-MEM-0002",
        project_id="memproj",
        version_id="v1",
        title="非列表预期异常校验",
        expectations="CORRUPT_NON_LIST",  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError):
        wf_bridge._case_to_test_point(bad_non_list)


# ---------------------------------------------------------------- 2. Per-Case Fault Isolation


async def test_per_case_fault_isolation_across_review_script_gen_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_test_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AQA_SCRIPT_IDEMPOTENCY_RUNS", "1")
    monkeypatch.setenv("AQA_REPRO_TIMES", "0")

    class _ItemsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            raw = json.dumps({"status": "ok", "count": 2}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _ItemsHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        with session_scope() as db:
            db.add(
                ProjectRow(
                    id="isoproj",
                    code="ISOP",
                    name="Fault Isolation Project",
                    allowed_hosts=["127.0.0.1"],
                    default_auth={
                        "strategy": "static_token",
                        "options": {"header_name": "Authorization", "scheme": "Bearer "},
                    },
                )
            )
            db.flush()
            ver = VersionRow(project_id="isoproj", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            vid = ver.id
            db.add(AppSurfaceRow(project_id="isoproj", code="api", name="API", kind="api", base_url=base_url))
            db.add(
                ProjectAccountRow(
                    project_id="isoproj",
                    alias="tester_a",
                    role="USER",
                    credentials_encrypted={"token": encrypt_value("tok-a")},
                )
            )
            # 用例 1：带 EXP-01 非规范预期编号（应自动修复并成功生成/执行）
            tc_ok1 = CaseRow(
                code="TP-ISOP-0001",
                project_id="isoproj",
                version_id=vid,
                title="正常用例一（EXP-01 自动归一化）",
                module="items",
                dimension="functional",
                priority="P0",
                kinds=["api"],
                actor="tester_a",
                steps=["GET /api/items"],
                expectations=[{"id": "EXP-01", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                status="approved",
            )
            # 用例 2：彻底损坏的数据（非法 code 且预期 id 为纯非法符号），应单条告警跳过，不拖垮其余用例
            tc_corrupt = CaseRow(
                code="!!!CORRUPT_CODE!!!",
                project_id="isoproj",
                version_id=vid,
                title="损坏用例（应被单条隔离跳过）",
                module="items",
                dimension="functional",
                priority="P1",
                kinds=["api"],
                actor="tester_a",
                steps=["GET /api/items"],
                expectations=[{"id": "???", "check": "api", "text": "损坏的预期编号"}],
                status="approved",
            )
            # 用例 3：带 exp_02 非规范预期编号（应自动修复为 E2 并成功生成/执行）
            tc_ok2 = CaseRow(
                code="TP-ISOP-0003",
                project_id="isoproj",
                version_id=vid,
                title="正常用例三（exp_02 自动归一化）",
                module="items",
                dimension="functional",
                priority="P1",
                kinds=["api"],
                actor="tester_a",
                steps=["GET /api/items"],
                expectations=[{"id": "exp_02", "check": "api", "text": "返回 count=2", "key_values": ["2"]}],
                status="approved",
            )
            sg_task = AgentTaskRow(
                project_id="isoproj",
                version_id=vid,
                workflow="script_generation",
                status="running",
            )
            rv_task = AgentTaskRow(
                project_id="isoproj",
                version_id=vid,
                workflow="case_review",
                status="running",
            )
            run_row = RunRow(
                project_id="isoproj",
                version_id=vid,
                kind="requirement",
                status="running",
            )
            ex_task = AgentTaskRow(
                project_id="isoproj",
                version_id=vid,
                workflow="test_execution",
                status="running",
            )
            db.add_all([tc_ok1, tc_corrupt, tc_ok2, sg_task, rv_task, run_row, ex_task])
            db.flush()
            all_cids = [tc_ok1.id, tc_corrupt.id, tc_ok2.id]
            ok1_id, ok2_id = tc_ok1.id, tc_ok2.id
            sg_tid, rv_tid, run_id, ex_tid = sg_task.id, rv_task.id, run_row.id, ex_task.id

        seen_target_expectations: dict[str, list[dict[str, Any]]] = {}

        async def _fake_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}

            if task.workflow == "case_review":
                rev_in = json.loads((work / ".aqa-context" / "review_input.json").read_text(encoding="utf-8"))
                # 损坏的 tc_corrupt 已被隔离跳过，仅 2 条有效用例进入评审载荷
                assert len(rev_in["cases"]) == 2
                res = await tools["submit_review"](
                    {
                        "summary": "评审通过有效用例",
                        "items": [
                            {"test_case_id": c["id"], "verdict": "pass", "issues": []}
                            for c in rev_in["cases"]
                        ],
                    }
                )
                assert not res.get("is_error"), res
                return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", context_manifest=manifest)

            if task.workflow == "script_generation":
                tc_meta = json.loads((work / ".aqa-context" / "target_case.json").read_text(encoding="utf-8"))
                code = tc_meta["code"]
                seen_target_expectations[code] = tc_meta["expectations"]
                exp_id = tc_meta["expectations"][0]["id"]
                kv = tc_meta["expectations"][0]["key_values"][0]
                fn_name = f"test_{code.lower().replace('-', '_')}"
                actual_expr = "r.status_code" if kv == "200" else 'r.json()["count"]'
                src = (
                    "from aqa.runtime import check\n"
                    f'TEST_POINT_ID = "{code}"\n'
                    f"def {fn_name}(api):\n"
                    '    r = api("tester_a").get("/api/items")\n'
                    f'    check("{exp_id}", {actual_expr}, "==", {int(kv)})\n'
                )
                save_res = await tools["save_verified_script"]({"source_code": src, "verdict": "passed"})
                assert not save_res.get("is_error"), save_res
                return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", context_manifest=manifest)

            raise AssertionError(f"Unexpected workflow: {task.workflow}")

        monkeypatch.setattr(runner_mod, "run_agent", _fake_agent)

        # 1) case_review 单条容错
        await workflows.run_case_review(rv_tid, "isoproj", vid, None, None, False, None, case_ids=all_cids)
        with session_scope() as db:
            rv_row = db.get(AgentTaskRow, rv_tid)
            assert rv_row is not None and rv_row.status == "completed"
            assert any(ev.get("type") == "case_conversion_warning" for ev in recent(db, rv_row.id))

        # 2) script_generation 单条容错 + 内存 Expectation ID 归一化
        await workflows.run_script_generation(sg_tid, "isoproj", all_cids, "executable", None)
        assert seen_target_expectations["TP-ISOP-0001"][0]["id"] == "E1"
        assert seen_target_expectations["TP-ISOP-0003"][0]["id"] == "E2"

        with session_scope() as db:
            sg_row = db.get(AgentTaskRow, sg_tid)
            assert sg_row is not None and sg_row.status == "completed", sg_row.error if sg_row else ""
            assert any(ev.get("type") == "case_conversion_warning" for ev in recent(db, sg_row.id))
            scripts_out = sg_row.result["scripts"]
            assert len(scripts_out) == 3
            by_code = {s["test_case_code"]: s for s in scripts_out}
            assert by_code["TP-ISOP-0001"]["verification_status"] == "passed"
            assert by_code["TP-ISOP-0003"]["verification_status"] == "passed"
            assert by_code["!!!CORRUPT_CODE!!!"]["status"] == "skipped_invalid"
            saved_scripts = db.scalars(
                select(ScriptRow).where(ScriptRow.test_case_id.in_([ok1_id, ok2_id]))
            ).all()
            assert len(saved_scripts) == 2

        # 3) test_execution 单条容错：混入损坏用例不影响其余 2 条脚本正常批量执行
        await workflows.run_test_execution(ex_tid, "isoproj", vid, run_id, all_cids, "requirement", False, None)
        with session_scope() as db:
            ex_row = db.get(AgentTaskRow, ex_tid)
            assert ex_row is not None and ex_row.status == "completed", ex_row.error if ex_row else ""
            assert any(ev.get("type") == "case_conversion_warning" for ev in recent(db, ex_row.id))
            fin_run = db.get(RunRow, run_id)
            assert fin_run is not None and fin_run.status == "completed"
            assert fin_run.summary.get("passed") == 2
            res_rows = db.scalars(select(ResultRow).where(ResultRow.run_id == run_id)).all()
            assert len(res_rows) == 2 and all(r.outcome == "passed" for r in res_rows)
    finally:
        srv.shutdown()
        _teardown_test_env()


# ---------------------------------------------------------------- 3. Dual-Surface Web UI E2E Prompt Mandate


async def test_web_ui_e2e_mandate_injected_for_web_projects_and_skipped_for_api_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_test_env(tmp_path, monkeypatch)
    try:
        with session_scope() as db:
            # 项目 A：带活跃 Web UI 端 + API 端
            db.add(ProjectRow(id="webproj", code="WEBP", name="Fullstack Web App", allowed_hosts=["127.0.0.1"]))
            # 项目 B：仅 API 端（无 Web/H5 UI 端）
            db.add(ProjectRow(id="apiproj", code="APIP", name="Pure Backend API", allowed_hosts=["127.0.0.1"]))
            db.flush()
            v_web = VersionRow(project_id="webproj", name="v1.0.0", status="active")
            v_api = VersionRow(project_id="apiproj", name="v1.0.0", status="active")
            db.add_all([v_web, v_api])
            db.flush()
            v_web_id, v_api_id = v_web.id, v_api.id

            db.add_all(
                [
                    AppSurfaceRow(
                        project_id="webproj",
                        code="web",
                        name="Web Portal",
                        kind="web",
                        base_url="http://127.0.0.1:18080",
                    ),
                    AppSurfaceRow(
                        project_id="webproj",
                        code="api",
                        name="Backend API",
                        kind="api",
                        base_url="http://127.0.0.1:18080/api",
                    ),
                    AppSurfaceRow(
                        project_id="apiproj",
                        code="api",
                        name="Backend API",
                        kind="api",
                        base_url="http://127.0.0.1:19090/api",
                    ),
                    ProjectAccountRow(project_id="webproj", alias="buyer_a", role="USER"),
                    ProjectAccountRow(project_id="apiproj", alias="svc_client", role="USER"),
                ]
            )
            ui_case = CaseRow(
                code="TP-WEBP-0001",
                project_id="webproj",
                version_id=v_web_id,
                title="个人资料表单保存并刷新页面后逐字段回读校验",
                module="资料设置",
                dimension="functional",
                priority="P0",
                kinds=["ui", "api"],
                surfaces=["web"],
                actor="buyer_a",
                steps=["打开个人资料页面填写姓名与城市并点击保存按钮", "刷新页面检查各输入框回显与接口一致"],
                expectations=[{"id": "E1", "check": "ui", "text": "刷新后姓名与城市未错位", "key_values": ["姓名"]}],
                status="approved",
            )
            t_design_web = AgentTaskRow(project_id="webproj", version_id=v_web_id, workflow="case_design", status="running")
            t_review_web = AgentTaskRow(project_id="webproj", version_id=v_web_id, workflow="case_review", status="running")
            t_script_web = AgentTaskRow(project_id="webproj", version_id=v_web_id, workflow="script_generation", status="running")
            t_design_api = AgentTaskRow(project_id="apiproj", version_id=v_api_id, workflow="case_design", status="running")
            db.add_all([ui_case, t_design_web, t_review_web, t_script_web, t_design_api])
            db.flush()
            ui_case_id = ui_case.id
            tid_dw, tid_rw, tid_sw, tid_da = t_design_web.id, t_review_web.id, t_script_web.id, t_design_api.id

        captured_prompts: dict[str, str] = {}

        async def _capture_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            key = f"{task.project.id}:{task.workflow}:{task.label}"
            captured_prompts[key] = task.prompt
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=1)

        monkeypatch.setattr(runner_mod, "run_agent", _capture_agent)

        await workflows.run_case_design(tid_dw, "webproj", v_web_id, None, ["functional", "ux"], 20, None)
        await workflows.run_case_review(tid_rw, "webproj", v_web_id, None, None, True, None, case_ids=[ui_case_id])
        await workflows.run_script_generation(tid_sw, "webproj", [ui_case_id], "executable", None)
        await workflows.run_case_design(tid_da, "apiproj", v_api_id, None, ["functional", "security"], 20, None)

        web_design_prompt = next(v for k, v in captured_prompts.items() if k.startswith("webproj:case_design:"))
        assert "45%–50%" in web_design_prompt
        assert "Web UI E2E" in web_design_prompt
        assert "field-by-field readback" in web_design_prompt
        assert "compound filter retention" in web_design_prompt
        assert "stepper/slider/counter" in web_design_prompt
        assert "multi-step wizard" in web_design_prompt
        assert "file upload boundary" in web_design_prompt

        web_review_prompt = next(v for k, v in captured_prompts.items() if k.startswith("webproj:case_review:"))
        assert "45%–50%" in web_review_prompt
        assert "missing_scenarios" in web_review_prompt

        web_script_prompt = next(v for k, v in captured_prompts.items() if k.startswith("webproj:script_generation:"))
        assert "Playwright" in web_script_prompt
        assert 'page_as("buyer_a", base="web")' in web_script_prompt
        assert "ui_login" in web_script_prompt
        assert "page.goto" in web_script_prompt
        assert "严禁绕过浏览器 UI" in web_script_prompt

        # 纯后端项目不注入浏览器 UI E2E 强制配比
        api_design_prompt = next(v for k, v in captured_prompts.items() if k.startswith("apiproj:case_design:"))
        assert "Web UI E2E Mandate" not in api_design_prompt
    finally:
        _teardown_test_env()


# ---------------------------------------------------------------- 4. Functional-Area Sharded Exploration & Role Matching


def _dummy_project_cfg(*, base_url: str = "http://127.0.0.1:8080", login_url: str = "") -> ProjectConfig:
    auth_opts = {"login_url": login_url} if login_url else {}
    return ProjectConfig(
        id="portal-app",
        code="PORTAL",
        name="Enterprise Portal",
        repos=[],
        environment=EnvironmentConfig(base_urls={"web": base_url}, allowed_hosts=["127.0.0.1"]),
        auth=AuthConfig(strategy="ai_auto", options=auth_opts),
        accounts=[
            Account(alias="member_std", role="USER", description="Normal non-admin user account"),
            Account(alias="org_owner", role="OWNER", description="Organization owner"),
            Account(alias="sys_admin", role="ADMIN", description="System administrator"),
        ],
    )


def test_plan_exploration_missions_area_sharding_and_privileged_actor_matching() -> None:
    cfg = _dummy_project_cfg(base_url="http://127.0.0.1:8080")
    # 故意将普通非管理员账号排在列表第 1 位，验证特权域不会盲取 accounts[0]
    accounts = [
        {"alias": "member_std", "role": "USER", "description": "Standard non-admin customer account"},
        {"alias": "sys_admin", "role": "ADMIN", "description": "Platform administrator"},
        {"alias": "org_owner", "role": "OWNER", "description": "Workspace super owner"},
    ]
    code_map = {
        "frontend_routes": [
            {"path": "/login", "component": "views/Login.vue"},
            {"path": "/user/logout", "component": "views/Logout.vue"},
            {"path": "/assets/logo.svg", "component": ""},
            {"path": "/catalog", "component": "views/CatalogList.vue"},
            {"path": "/catalog/:itemId", "component": "views/CatalogDetail.vue"},
            {"path": "/cart", "component": "views/ShoppingCart.vue"},
            {"path": "/orders", "component": "views/OrderList.vue"},
            {"path": "/orders/:orderId", "component": "views/OrderDetail.vue"},
            {"path": "/workspaces/:wsId/issues", "component": "views/IssueBoard.vue"},
            {"path": "/admin", "component": "views/AdminHome.vue"},
            {"path": "/admin/users", "component": "views/AdminUsers.vue"},
            {"path": "/organization/teams", "component": "views/OrgTeams.vue"},
            {"path": "/reports/financial", "component": "views/FinancialReports.vue"},
            {"path": "/user/settings/profile", "component": "views/UserProfileSettings.vue"},
            {"path": "/user/settings/tokens", "component": "views/UserTokens.vue"},
        ]
    }
    knowledge_docs = [
        {
            "title": "系统运维与配置手册",
            "category": "domain",
            "content_md": "## 系统全局配置\n入口路径: `/config/webhooks`\n支持配置回调重试与签名策略。",
        }
    ]
    rules = [
        {
            "code": "BR-0001",
            "title": "购物车数量步进需实时同步总价",
            "module": "cart",
            "surface_code": "web",
            "content": "用户在 /cart 点击加减按钮时总价与库存上限实时校验。",
        }
    ]
    personas = ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]

    missions = wf_autopilot._plan_exploration_missions(
        "portal-app",
        cfg,
        accounts,
        personas,
        {"exploration_max_sessions": 9, "enable_area_exploration": True},
        code_map,
        knowledge_docs,
        rules,
        surface_code="web",
    )

    # 1) 产出多分区互不重叠会话（<= max_sessions），且原请求的 4 类 persona 全部覆盖
    assert 6 <= len(missions) <= 9
    assert set(personas).issubset({m["persona"] for m in missions})
    area_keys = [m["area_key"] for m in missions]
    assert len(area_keys) == len(set(area_keys))

    # 2) /login、/user/logout、静态资源绝不作为探索起始路径，且 start_path 不含裸 :id 占位符
    start_paths = [m["start_path"] for m in missions]
    for forbidden in ("/login", "/user/logout", "/assets/logo.svg"):
        assert forbidden not in start_paths
    assert all(":" not in sp for sp in start_paths)
    assert any(sp != "/" for sp in start_paths)

    # 3) 角色感知账号绑定：admin / organization / reports / settings / config 必须绑定特权账号（org_owner / sys_admin），
    #    而 security_auditor 与普通商品/订单/购物车流必须绑定标准用户 member_std
    for m in missions:
        if m["requires_privileged"]:
            assert m["actor"] in ("org_owner", "sys_admin"), f"特权功能域 {m['area_key']} 误绑低权账号: {m}"
        if m["persona"] == "security_auditor":
            assert m["actor"] == "member_std"
            assert not m["requires_privileged"]
        if m["area_key"] in ("catalog", "cart", "orders"):
            assert m["actor"] == "member_std"
        # 章程包含对端协作账号别名、反首页观光与禁读后端源码纪律
        assert "严禁退回首页" in m["charter"]
        assert "后端代码仓源码" in m["charter"]
        assert any(peer in m["charter"] for peer in m["peer_actors"])

    # 4) 健康账号回退：当 org_owner 预检离线时自动切到 sys_admin；当所有管理员离线时优雅降级到 member_std
    missions_admin_fallback = wf_autopilot._plan_exploration_missions(
        "portal-app",
        cfg,
        accounts,
        personas,
        {"exploration_max_sessions": 9},
        code_map,
        knowledge_docs,
        rules,
        healthy_actors={"member_std", "sys_admin"},
    )
    priv_actors = {m["actor"] for m in missions_admin_fallback if m["requires_privileged"]}
    assert priv_actors == {"sys_admin"}

    missions_graceful = wf_autopilot._plan_exploration_missions(
        "portal-app",
        cfg,
        accounts,
        personas,
        {"exploration_max_sessions": 9},
        code_map,
        knowledge_docs,
        rules,
        healthy_actors={"member_std"},
    )
    assert all(m["actor"] == "member_std" for m in missions_graceful)


def test_plan_exploration_missions_hash_route_formatting_and_backward_compat() -> None:
    # 通过 login_url 识别 Hash 路由 SPA（/#/login），前端路由表即使写成 /dashboard、/profile 也应自动转为 /#/dashboard
    cfg_hash = _dummy_project_cfg(
        base_url="http://127.0.0.1:4200",
        login_url="http://127.0.0.1:4200/#/login",
    )
    accounts = [
        {"alias": "customer_one", "role": "USER", "description": "Regular customer"},
        {"alias": "portal_admin", "role": "ADMIN", "description": "Admin user"},
    ]
    spa_code_map = {
        "frontend_routes": [
            {"path": "/login"},
            {"path": "/search"},
            {"path": "/basket"},
            {"path": "/addresses"},
            {"path": "/administration"},
            {"path": "/dashboard/reports"},
        ]
    }
    personas = ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]

    hash_missions = wf_autopilot._plan_exploration_missions(
        "spa-app",
        cfg_hash,
        accounts,
        personas,
        {"exploration_max_sessions": 8},
        spa_code_map,
        [],
        [],
    )
    assert len(hash_missions) == 5
    by_area = {m["area_key"]: m for m in hash_missions}
    assert by_area["search"]["start_path"] == "/#/search"
    assert by_area["basket"]["start_path"] == "/#/basket"
    assert by_area["addresses"]["start_path"] == "/#/addresses"
    assert by_area["administration"]["start_path"] == "/#/administration"
    assert by_area["dashboard"]["start_path"] == "/#/dashboard/reports"
    assert by_area["administration"]["actor"] == "portal_admin"
    assert by_area["dashboard"]["actor"] == "portal_admin"
    assert by_area["basket"]["actor"] == "customer_one"

    # 向后兼容：显式关闭 enable_area_exploration=False 或功能域 < 3 时退回原有人设列表模式
    compat_missions = wf_autopilot._plan_exploration_missions(
        "spa-app",
        cfg_hash,
        accounts,
        ["security_auditor", "ux_inspector"],
        {"enable_area_exploration": False},
        spa_code_map,
        [],
        [],
    )
    assert len(compat_missions) == 2
    assert [m["persona"] for m in compat_missions] == ["security_auditor", "ux_inspector"]
    assert compat_missions[0]["actor"] == "customer_one"
    assert compat_missions[1]["actor"] == "portal_admin"
    assert all(m["start_path"] == "/" for m in compat_missions)


def test_plan_exploration_missions_container_subsharding_and_overflow_folding() -> None:
    cfg = _dummy_project_cfg(base_url="http://127.0.0.1:8080")
    accounts = [
        {"alias": "operator_user", "role": "USER"},
        {"alias": "root_admin", "role": "ADMIN"},
    ]
    # 1) 顶层容器前缀 /system/* 包含多个独立二级子系统时自动展开二级分片
    nested_cm = {
        "frontend_routes": [
            {"path": "/system/users"},
            {"path": "/system/roles"},
            {"path": "/system/menus"},
            {"path": "/system/audit"},
        ]
    }
    sub_missions = wf_autopilot._plan_exploration_missions(
        "backoffice",
        cfg,
        accounts,
        ["flow_walker", "ux_inspector"],
        {"exploration_max_sessions": 6},
        nested_cm,
        [],
        [],
    )
    assert len(sub_missions) == 4
    assert {m["start_path"] for m in sub_missions} == {
        "/system/users",
        "/system/roles",
        "/system/menus",
        "/system/audit",
    }
    assert all(m["actor"] == "root_admin" for m in sub_missions)

    # 2) 12 个功能域在 exploration_max_sessions=10 时收敛为 10 个并发会话，且尾部 2 个域折叠入 sibling_routes 零遗漏
    twelve_routes = [{"path": f"/module_{idx:02d}"} for idx in range(1, 13)]
    capped_missions = wf_autopilot._plan_exploration_missions(
        "mega-app",
        cfg,
        accounts,
        ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"],
        {"exploration_max_sessions": 10},
        {"frontend_routes": twelve_routes},
        [],
        [],
    )
    assert len(capped_missions) == 10
    covered_paths = {m["start_path"] for m in capped_missions}
    for m in capped_missions:
        covered_paths.update(m["sibling_routes"])
    assert {f"/module_{idx:02d}" for idx in range(1, 13)}.issubset(covered_paths)


async def test_autopilot_stage4_lock_fault_isolation_and_stage7_area_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_test_env(tmp_path, monkeypatch)
    try:
        with session_scope() as db:
            db.add(
                ProjectRow(
                    id="areaproj",
                    code="AREA",
                    name="Multi-Area Web App",
                    description="验证 Stage 4 锁定容错与 Stage 7 功能域分片落库",
                    allowed_hosts=["127.0.0.1"],
                    default_auth={
                        "strategy": "static_token",
                        "options": {"header_name": "Authorization", "scheme": "Bearer "},
                    },
                )
            )
            db.flush()
            ver = VersionRow(project_id="areaproj", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            vid = ver.id
            db.add(
                AppSurfaceRow(
                    project_id="areaproj",
                    code="web",
                    name="Web Frontend",
                    kind="web",
                    base_url="http://127.0.0.1:18888",
                )
            )
            db.add_all(
                [
                    ProjectAccountRow(
                        project_id="areaproj",
                        alias="regular_member",
                        role="USER",
                        description="Non-admin standard user",
                        credentials_encrypted={"token": encrypt_value("tok-user")},
                    ),
                    ProjectAccountRow(
                        project_id="areaproj",
                        alias="site_admin",
                        role="ADMIN",
                        description="Site administrator",
                        credentials_encrypted={"token": encrypt_value("tok-admin")},
                    ),
                    KnowledgeDocRow(
                        project_id="areaproj",
                        title="Web 功能模块导航说明",
                        category="domain",
                        content_md=(
                            "## 商品目录\n入口路径: `/catalog`\n\n"
                            "## 订单中心\n入口路径: `/orders`\n\n"
                            "## 组织与成员设置\n入口路径: `/organization/settings`\n\n"
                            "## 系统管理后台\n入口路径: `/admin/dashboard`\n"
                        ),
                    ),
                    # 预置 1 条损坏草稿用例，验证 Stage 4 自动锁定时单条隔离跳过且不中断流水线
                    CaseRow(
                        code="!!!BAD_DRAFT!!!",
                        project_id="areaproj",
                        version_id=vid,
                        title="历史脏数据草稿",
                        dimension="functional",
                        priority="P2",
                        actor="regular_member",
                        steps=["访问页面"],
                        expectations=[{"id": "---", "check": "ui", "text": "损坏编号"}],
                        status="draft",
                    ),
                ]
            )
            master = AgentTaskRow(
                project_id="areaproj",
                version_id=vid,
                workflow="full_auto",
                status="running",
                created_by="admin",
            )
            db.add(master)
            db.flush()
            master_id = master.id

        async def _fake_design_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}
            if task.workflow == "case_design":
                res = await tools["save_test_cases"](
                    {
                        "test_cases": [
                            {
                                "title": "商品目录筛选与排序状态保持 E2E 校验",
                                "module": "商品目录",
                                "dimension": "functional",
                                "priority": "P0",
                                "kinds": ["ui", "api"],
                                "surfaces": ["web"],
                                "actor": "regular_member",
                                "steps": ["打开 /catalog 筛选分类并切换排序方向"],
                                "expectations": [
                                    {"id": "EXP-01", "check": "ui", "text": "筛选标签保持且列表降序排列", "key_values": ["catalog"]}
                                ],
                            }
                        ]
                    }
                )
                assert not res.get("is_error"), res
            elif task.workflow == "case_review":
                import json as _json

                rev_in = _json.loads((work / ".aqa-context" / "review_input.json").read_text(encoding="utf-8"))
                await tools["submit_review"](
                    {
                        "summary": "valid cases pass",
                        "items": [
                            {"test_case_id": c["id"], "verdict": "pass", "issues": []}
                            for c in (rev_in.get("cases") or [])
                        ],
                    }
                )
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", context_manifest=manifest)

        async def _fake_run_exploration(exp_task_id: str, session_id: str, model: str | None) -> None:
            with session_scope() as db_e:
                es = db_e.get(ExplorationSessionRow, session_id)
                if es:
                    es.status = "completed"
                    es.steps_executed = 5
                    es.pages_visited = [es.start_path]
            wf_bridge._finish_task(exp_task_id, "completed", {"session_id": session_id, "steps": 5})

        monkeypatch.setattr(runner_mod, "run_agent", _fake_design_agent)
        monkeypatch.setattr(wf_exploration, "run_exploration", _fake_run_exploration)

        await workflows.run_full_auto_pipeline(
            master_id,
            "areaproj",
            vid,
            {
                "run_rule_extraction": False,
                "run_case_review": True,
                "run_script_and_execute": False,
                "run_exploration": True,
                "exploration_personas": ["flow_walker", "security_auditor"],
                "exploration_max_sessions": 6,
                "generate_report": True,
                "created_by": "admin",
            },
            None,
        )

        with session_scope() as db:
            m_row = db.get(AgentTaskRow, master_id)
            assert m_row is not None and m_row.status == "completed", m_row.error if m_row else ""
            assert any(ev.get("type") == "case_conversion_warning" for ev in recent(db, m_row.id))

            locked_cases = db.scalars(
                select(CaseRow).where(CaseRow.project_id == "areaproj", CaseRow.status == "approved")
            ).all()
            assert len(locked_cases) == 1
            assert locked_cases[0].expectations[0]["id"] == "E1"
            assert locked_cases[0].locked_hash

            exp_rows = db.scalars(
                select(ExplorationSessionRow).where(ExplorationSessionRow.project_id == "areaproj")
            ).all()
            assert len(exp_rows) == 4
            by_path = {es.start_path: es for es in exp_rows}
            assert set(by_path) == {"/catalog", "/orders", "/organization/settings", "/admin/dashboard"}
            assert by_path["/organization/settings"].actor == "site_admin"
            assert by_path["/admin/dashboard"].actor == "site_admin"
            assert by_path["/catalog"].actor == "regular_member"
            assert by_path["/orders"].actor == "regular_member"
    finally:
        _teardown_test_env()


async def test_cross_module_prompts_persona_and_responsive_layout_tool_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_test_env(tmp_path, monkeypatch)
    try:
        import aqa.agent.prompts as agent_prompts
        import aqa.exploration as exp_mod

        # (c) 模拟合并后 prompts.py 导出的全栈质量猎手准则与专属系统提示词
        monkeypatch.setattr(
            agent_prompts,
            "FULLSTACK_QA_PHILOSOPHY",
            "## Triangle Oracle Mandate: UI <-> API <-> DB",
            raising=False,
        )
        monkeypatch.setattr(
            agent_prompts,
            "EXPLORATION_SYSTEM",
            "EXPLORATION_SYSTEM_UPGRADED_SENTINEL",
            raising=False,
        )
        assert "Triangle Oracle Mandate" in wf_bridge._compose_workflow_system_append("基础设计提示")
        assert (
            wf_bridge._compose_workflow_system_append("兜底探索提示", preferred_attr="EXPLORATION_SYSTEM")
            == "EXPLORATION_SYSTEM_UPGRADED_SENTINEL"
        )

        # (b) 模拟合并后 exploration.py 导出的增强 PERSONA_PROMPTS 与带 persona/check_responsive_layout 的会话类
        monkeypatch.setattr(
            exp_mod,
            "PERSONA_PROMPTS",
            {
                **workflows.PERSONA_PROMPTS,
                "ux_inspector": "UPGRADED_UX_PERSONA_ORACLE_PROMPT",
            },
            raising=False,
        )
        assert wf_exploration._get_persona_prompt_text("ux_inspector") == "UPGRADED_UX_PERSONA_ORACLE_PROMPT"

        captured_session_init: dict[str, Any] = {}
        responsive_calls: list[tuple[int, int]] = []

        class _FakeBrowserExplorerSession:
            def __init__(
                self,
                project: ProjectConfig,
                surface_code: str,
                screenshot_dir: Path,
                *,
                max_steps: int = 50,
                allow_destructive: bool = False,
                persona: str | None = None,
            ) -> None:
                captured_session_init["persona"] = persona
                captured_session_init["surface_code"] = surface_code
                self.surface_code = surface_code
                self._current_actor = "tester_u"
                self.steps: list[Any] = []
                self.visited_urls: list[str] = ["http://127.0.0.1:18080/dashboard"]

            def start(self, actor: str | None = None, start_path: str = "/") -> dict[str, Any]:
                return {"step": 1, "url": f"http://127.0.0.1:18080{start_path}", "interactive_elements": ["[0] button"]}

            def check_responsive_layout(self, width: int = 390, height: int = 844) -> dict[str, Any]:
                responsive_calls.append((width, height))
                return {
                    "step": 2,
                    "url": "http://127.0.0.1:18080/dashboard",
                    "ui_anomalies": [{"kind": "responsive_overlap"}],
                    "responsive_layout": {"viewport_tested": f"{width}x{height}", "anomalies_count": 1},
                }

            def close(self) -> None:
                return None

        monkeypatch.setattr(exp_mod, "BrowserExplorerSession", _FakeBrowserExplorerSession)

        with session_scope() as db:
            db.add(ProjectRow(id="xmodproj", code="XMOD", name="Cross Module App", allowed_hosts=["127.0.0.1"]))
            db.flush()
            ver = VersionRow(project_id="xmodproj", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            db.add(
                AppSurfaceRow(
                    project_id="xmodproj",
                    code="web",
                    name="Web",
                    kind="web",
                    base_url="http://127.0.0.1:18080",
                )
            )
            db.add(ProjectAccountRow(project_id="xmodproj", alias="tester_u", role="USER"))
            es = ExplorationSessionRow(
                project_id="xmodproj",
                version_id=ver.id,
                title="响应式与跨模块联动测试",
                charter="验证 browser_check_responsive_layout MCP 工具注册",
                persona="ux_inspector",
                surface_code="web",
                actor="tester_u",
                start_path="/dashboard",
                max_steps=15,
                status="running",
            )
            t_exp = AgentTaskRow(project_id="xmodproj", version_id=ver.id, workflow="exploration", status="running")
            db.add_all([es, t_exp])
            db.flush()
            es_id, t_exp_id = es.id, t_exp.id

        observed_exp_task: dict[str, Any] = {}

        async def _fake_exp_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            observed_exp_task["system_append"] = task.system_append
            observed_exp_task["prompt"] = task.prompt
            tools = {t.name: t.handler for t in task.mcp_tools}
            observed_exp_task["tool_names"] = sorted(tools)
            # (a) 直接调用注册的 browser_check_responsive_layout 工具验证参数透传
            resp = await tools["browser_check_responsive_layout"]({"width": 390, "height": 844})
            assert not resp.get("is_error"), resp
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=2)

        monkeypatch.setattr(runner_mod, "run_agent", _fake_exp_agent)
        await workflows.run_exploration(t_exp_id, es_id, None)

        assert "browser_check_responsive_layout" in observed_exp_task["tool_names"]
        assert responsive_calls == [(390, 844)]
        assert captured_session_init["persona"] == "ux_inspector"
        assert observed_exp_task["system_append"] == "EXPLORATION_SYSTEM_UPGRADED_SENTINEL"
        assert "UPGRADED_UX_PERSONA_ORACLE_PROMPT" in observed_exp_task["prompt"]
    finally:
        _teardown_test_env()



async def test_mixed_regression_generates_and_selects_scripts_per_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """同一个 web 入口、同一个回归批次，脚本类型和浏览器要求必须按用例隔离。"""
    from aqa.quality_gates import select_executable_scripts

    _setup_test_env(tmp_path, monkeypatch)
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="shop", code="SHOP", name="商城", allowed_hosts=["127.0.0.1"]))
            db.flush()
            version = VersionRow(project_id="shop", name="1.0", status="active")
            db.add(version)
            db.flush()
            db.add(AppSurfaceRow(project_id="shop", code="web", name="商城", kind="web", base_url="http://127.0.0.1:4821"))
            task = AgentTaskRow(project_id="shop", version_id=version.id, workflow="script_generation", status="running")
            db.add(task)
            cases = [
                CaseRow(
                    project_id="shop", version_id=version.id, code=f"TP-SHOP-000{i}", title="订单核对",
                    kinds=kinds, surfaces=["web"], steps=["检查订单"], status="approved",
                    expectations=[{"id": "E1", "check": kinds[0], "text": "核对订单"}],
                    regression_kind="api",  # 历史混合用例误标，仍应保护
                )
                for i, kinds in enumerate((["ui", "api", "db"], ["api", "db"]), 1)
            ]
            db.add_all(cases)
            db.flush()
            task_id, ids = task.id, [c.id for c in cases]
            db.add(ScriptRow(test_case_id=ids[0], test_case_version=1, kind="regression_api", version=1,
                             filename="test_old.py", source_code="def test_old(): pass", verification_status="passed"))
            db.flush()
            selection = select_executable_scripts(db, cases, preferred_kind="regression_api")
            assert selection.stale[0].reason_code == "SCRIPT_STALE_KIND"
            assert not selection.runnable

        prompts = {}

        async def generate(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            ui = "TP-SHOP-0001" in task.label
            prompts[ui] = task.prompt
            save = next(t.handler for t in task.mcp_tools if t.name == "save_verified_script")
            src = ('def test_ui(page_as):\n    page = page_as(None)\n    check("E1", page.title(), "==", "商城")'
                   if ui else 'def test_api(api):\n    check("E1", api().get("/orders").status_code, "==", 200)')
            result = await save({"source_code": src, "verdict": "unverified"})
            assert not result.get("is_error"), result
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1")

        monkeypatch.setattr(runner_mod, "run_agent", generate)
        await workflows.run_script_generation(task_id, "shop", ids, "regression_api", None)
        assert "Playwright" in prompts[True] and "不得启动浏览器" not in prompts[True]
        assert "不得启动浏览器" in prompts[False] and "Playwright" not in prompts[False]
        with session_scope() as db:
            for preferred in (None, "regression_api"):
                selection = select_executable_scripts(db, cases, preferred_kind=preferred)
                assert selection.runnable[ids[0]].kind == "executable"
                assert selection.runnable[ids[1]].kind == "regression_api"
    finally:
        _teardown_test_env()
