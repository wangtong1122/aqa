"""页面级任务工作台作用域过滤、清理接口及智能体深度遥测单测。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Self

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from fastapi.testclient import TestClient

import aqa.agent.runner as runner_mod
from aqa.agent.runner import (
    AgentTask,
    _compact_value,
    _summarize_tool_call,
    resolve_model_metadata,
    run_agent,
)
from aqa.config import EnvironmentConfig, ModelsConfig, ProjectConfig, RuntimeSettings
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import AgentTaskRow, TaskEventRow
from aqa.guard.hooks import GuardPolicy
from aqa.sandbox_driver import reset_sandbox_driver
from tests.helpers import seed_demo_projects, seed_models


@pytest.mark.asyncio
async def test_guard_policy_on_deny_callback(tmp_path: Path) -> None:
    denied: list[tuple[str, str, dict[str, Any]]] = []
    work = tmp_path / "work"
    work.mkdir()
    policy = GuardPolicy(
        read_roots=[tmp_path / "repo"],
        write_roots=[work],
        cwd=work,
        on_deny=lambda tool_name, reason, inp: denied.append((tool_name, reason, inp)),
    )
    hook = policy.make_hook()

    res = await hook({"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}}, "tu-1", None)
    assert res["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert len(denied) == 1
    assert denied[0][0] == "Read"
    assert "受保护路径" in denied[0][1]

    res_ok = await hook({"tool_name": "Write", "tool_input": {"file_path": str(work / "note.txt")}}, "tu-2", None)
    assert res_ok == {}
    assert len(denied) == 1


@pytest.mark.asyncio
async def test_runner_telemetry_events_and_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models_cfg = ModelsConfig(
        providers={"cangqiong": {"type": "cangqiong"}},
        models={"glm-5.1": {"provider": "cangqiong", "protocol": "openai_chat", "upstream_model": "GLM-5.1"}},
        routes={"default": "glm-5.1", "case_design": "glm-5.1"},
    )
    meta = resolve_model_metadata(models_cfg, "case_design", None)
    assert meta["alias"] == "glm-5.1"
    assert meta["upstream_model"] == "GLM-5.1"
    assert meta["provider"] == "cangqiong"
    assert meta["protocol"] == "openai_chat"
    assert "case_design" in meta["route_source"]

    assert "读取文件" in _summarize_tool_call("Read", {"file_path": "src/main.py"})
    assert "3 条" in _summarize_tool_call("mcp__aqa__save_test_cases", {"test_cases": [1, 2, 3]})
    compacted = _compact_value({"big": "x" * 2000}, max_str=100)
    assert "共 2000 字符" in compacted["big"]

    # 准备运行环境与 mock ClaudeSDKClient
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'models.db'}")
    init_db()
    seed_models(
        {
            "providers": {"cangqiong": {"type": "cangqiong"}},
            "models": {
                "glm-5.1": {"provider": "cangqiong", "protocol": "openai_chat", "upstream_model": "GLM-5.1"}
            },
            "routes": {"default": "glm-5.1", "case_design": "glm-5.1"},
        }
    )
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)

    class _FakeClient:
        def __init__(self, options: Any) -> None:
            self.options = options

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def query(self, prompt: str) -> None:
            assert prompt.count("金额保留两位小数") == 1
            assert "只在评审检查" not in prompt
            assert len(self.options.skills) == 1
            entry = Path(self.options.cwd) / ".claude/skills" / self.options.skills[0] / "SKILL.md"
            assert "金额保留两位小数" in entry.read_text(encoding="utf-8")

        async def receive_response(self):
            yield AssistantMessage(
                content=[
                    ThinkingBlock(thinking="先检查需求文档与业务规则边界", signature="sig"),
                    ToolUseBlock(id="call-1", name="Read", input={"file_path": "README.md"}),
                ],
                model="GLM-5.1",
                usage={"input_tokens": 120, "output_tokens": 45},
            )
            yield UserMessage(
                content=[ToolResultBlock(tool_use_id="call-1", content="file content ok", is_error=False)],
            )
            yield AssistantMessage(
                content=[TextBlock(text="已完成分析并生成测试用例总结")],
                model="GLM-5.1",
                usage={"input_tokens": 180, "output_tokens": 60},
                stop_reason="end_turn",
            )
            yield ResultMessage(
                subtype="success",
                duration_ms=1520,
                duration_api_ms=1100,
                is_error=False,
                num_turns=2,
                session_id="sess-1",
                total_cost_usd=0.0042,
                usage={"input_tokens": 300, "output_tokens": 105},
                result="已完成分析并生成测试用例总结",
                stop_reason="end_turn",
            )

    monkeypatch.setattr(runner_mod, "ClaudeSDKClient", _FakeClient)

    captured: list[tuple[str, str, dict[str, Any]]] = []
    proj = ProjectConfig(
        id="demo",
        code="DEMO",
        name="演示项目",
        agent_skills={"skills": [
            {"name": "金额", "content": "金额保留两位小数", "workflows": ["case_design"]},
            {"name": "评审", "content": "只在评审检查", "workflows": ["case_review"]},
        ]},
        repos=[],
        environment=EnvironmentConfig(base_urls={"web": "http://127.0.0.1:3000"}),
    )
    task = AgentTask(
        workflow="case_design",
        project=proj,
        prompt="请生成测试",
        system_append="保持简洁",
        builtin_tools=["Read"],
        mcp_tools=[],
        skills=[],
        max_turns=10,
        label="测试设计智能体",
        on_event=lambda k, m, d: captured.append((k, m, d)),
    )

    res = await run_agent(task, RuntimeSettings(task_token_secret="s" * 40))

    assert res.status == "completed"
    assert res.upstream_model == "GLM-5.1"
    assert res.provider == "cangqiong"
    assert res.protocol == "openai_chat"
    assert res.duration_api_ms == 1100
    assert res.total_cost_usd == pytest.approx(0.0042)
    assert res.tool_calls == {"Read": 1}

    kinds = [k for k, _, _ in captured]
    assert kinds == ["agent_init", "model_turn", "tool_call", "tool_result", "llm_text", "agent_summary"]
    assert len(captured[0][2]["input_versions"]["系统提示"]) == 12
    assert len(captured[0][2]["input_versions"]["项目技能 · 金额"]) == 12
    assert captured[0][2]["preparation_ms"] >= 0
    assert task.prompt == "请生成测试" and task.skills == []
    assert "先检查需求" not in str(captured)
    assert "先检查需求" not in (Path(res.session_dir) / "transcript.jsonl").read_text()
    assert captured[1][2]["turn"] == 1
    assert captured[3][2]["tool"] == "Read"
    assert captured[3][2]["output_preview"] == "file content ok"
    assert captured[5][2]["usage"]["total_tokens"] == 405


def test_task_scope_filtering_delete_and_cleanup_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'tasks.db'}")
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_sandbox_driver()
    reset_engine()
    init_db()

    with session_scope() as db:
        seed_demo_projects(db)

    from aqa.api.app import create_app

    client = TestClient(create_app())
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    proj = client.get("/api/v1/projects/finops", headers=headers).json()
    vid = proj["versions"][0]["id"]

    with session_scope() as db:
        t_rules = AgentTaskRow(project_id="finops", version_id=None, workflow="rule_extraction", status="completed", created_by="admin")
        t_tc_design = AgentTaskRow(project_id="finops", version_id=vid, workflow="case_design", status="completed", created_by="admin")
        t_tc_review = AgentTaskRow(project_id="finops", version_id=vid, workflow="case_review", status="running", created_by="admin")
        t_tc_script = AgentTaskRow(
            project_id="finops", version_id=vid, workflow="script_generation", status="failed",
            payload={"kind": "executable"}, created_by="admin",
        )
        t_tc_run = AgentTaskRow(
            project_id="finops", version_id=vid, workflow="test_execution", status="completed",
            payload={"kind": "requirement"}, created_by="admin",
        )
        t_reg_script = AgentTaskRow(
            project_id="finops", version_id=vid, workflow="script_generation", status="completed",
            payload={"kind": "regression_api"}, created_by="admin",
        )
        t_reg_run = AgentTaskRow(
            project_id="finops", version_id=vid, workflow="test_execution", status="cancelled",
            payload={"kind": "regression"}, created_by="admin",
        )
        t_exp = AgentTaskRow(project_id="finops", version_id=vid, workflow="exploration", status="completed", created_by="admin")
        db.add_all([t_rules, t_tc_design, t_tc_review, t_tc_script, t_tc_run, t_reg_script, t_reg_run, t_exp])
        db.flush()
        ids = {
            "rules": t_rules.id,
            "tc_design": t_tc_design.id,
            "tc_review": t_tc_review.id,
            "tc_script": t_tc_script.id,
            "tc_run": t_tc_run.id,
            "reg_script": t_reg_script.id,
            "reg_run": t_reg_run.id,
            "exp": t_exp.id,
        }

    # 1. 各页面作用域互不串页（且 API 统一输出规范 workflow 名称）
    rules_list = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=rules", headers=headers).json()
    assert [x["id"] for x in rules_list] == [ids["rules"]]
    assert rules_list[0]["workflow"] == "rule_extraction"

    tc_list = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=test_cases", headers=headers).json()
    assert {x["id"] for x in tc_list} == {ids["tc_design"], ids["tc_review"], ids["tc_script"], ids["tc_run"], ids["reg_script"]}

    reg_list = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=regression", headers=headers).json()
    assert {x["id"] for x in reg_list} == {ids["reg_run"]}

    exp_list = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=exploration", headers=headers).json()
    assert [x["id"] for x in exp_list] == [ids["exp"]]

    # 即使最近三条都是其他页面的任务，也能拿到本页最新一条。
    latest = client.get("/api/v1/tasks?project_id=finops&scope=rules&limit=1", headers=headers)
    assert [t["id"] for t in latest.json()] == [ids["rules"]]

    # 详情和 SSE 使用同一游标，切换到实时进度后不重复播放历史。
    with session_scope() as db:
        db.add(TaskEventRow(task_id=ids["exp"], payload={"type": "first"}))
    detail = client.get(f"/api/v1/tasks/{ids['exp']}", headers=headers).json()
    assert detail["events"] == [{"type": "first"}]
    with session_scope() as db:
        db.add(TaskEventRow(task_id=ids["exp"], payload={"type": "next"}))
    stream = client.get(
        f"/api/v1/events/tasks/{ids['exp']}", headers={**headers, "Last-Event-ID": detail["event_cursor"]}
    )
    assert '"first"' not in stream.text and '"next"' in stream.text and '"done"' in stream.text

    # 2. 单条删除：运行中任务返回 409，已结束任务返回 200
    del_running = client.delete(f"/api/v1/tasks/{ids['tc_review']}", headers=headers)
    assert del_running.status_code == 409

    del_done = client.delete(f"/api/v1/tasks/{ids['tc_design']}", headers=headers)
    assert del_done.status_code == 200
    assert del_done.json()["deleted"] == ids["tc_design"]

    # 3. 批量清理仅清理目标作用域已结束任务，保留运行中任务与其他作用域任务
    scope = {"project_id": "finops", "version_id": vid, "scope": "test_cases"}
    selected_url = "/api/v1/tasks/cleanup-selected"
    for invalid in [scope, {**scope, "task_ids": None}]:
        assert client.post(selected_url, headers=headers, json=invalid).status_code == 422
    for task_ids, count in [([], 0), ([ids["tc_run"], ids["reg_run"], ids["tc_review"]], 1)]:
        response = client.post(selected_url, headers=headers, json={**scope, "task_ids": task_ids})
        assert response.json() == {"deleted_count": count}
    assert client.get(f"/api/v1/tasks/{ids['tc_script']}", headers=headers).status_code == 200
    assert client.post("/api/v1/tasks/cleanup", headers=headers, json={**scope, "scope": "typo"}).status_code == 422

    # 旧客户端仍可按作用域清理剩余任务。
    cleanup = client.post(
        "/api/v1/tasks/cleanup",
        headers=headers,
        json={"project_id": "finops", "version_id": vid, "scope": "test_cases"},
    )
    assert cleanup.status_code == 200
    assert cleanup.json()["deleted_count"] == 2  # tc_script 和 reg_script

    tc_after = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=test_cases", headers=headers).json()
    assert [x["id"] for x in tc_after] == [ids["tc_review"]]

    reg_after = client.get(f"/api/v1/tasks?project_id=finops&version_id={vid}&scope=regression", headers=headers).json()
    assert [x["id"] for x in reg_after] == [ids["reg_run"]]
