"""模块并行、上下文隔离与试跑前门禁。"""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from aqa.agent import runner
from aqa.agent.runner import AgentResult
from aqa.context import ProjectContextHub, db_schema_collector
from aqa.db.session import reset_engine, session_scope
from aqa.db.tables import AgentTaskRow, BusinessRuleRow, ProjectRow, VersionRow
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.guard.assertions import analyze_script
from aqa.store import Store
from aqa.workflows import run_case_design, script_trials
from aqa.workflows.design_modules import plan_groups
from tests.test_context_hub_and_workflows import _setup_platform_env
from tests.test_guards import GOOD_SCRIPT, _tp


def test_plan_respects_target_scope_and_ledger():
    rules = [
        {"module": name, "code": f"BR-{i:04d}"}
        for i, name in enumerate(["订单", "订单", "仓储", "退货", "支付", ""])
    ]
    groups = plan_groups(rules, scope="", target=7, concurrency=3)
    assert len(groups) == 3 and sum(g.target for g in groups) == 7
    assert sorted(m for g in groups for m in g.modules) == sorted(["订单", "仓储", "退货", "支付"])
    assert len(plan_groups(rules, scope="", target=1, concurrency=4)) == 1
    assert len(plan_groups(rules, scope="", target=0, concurrency=1)) == 1
    assert len(plan_groups(rules, scope="只测订单", target=0, concurrency=3)) == 1
    selected = plan_groups(rules, scope="核对退货与 BR-0004", target=0, concurrency=3)
    assert {g.modules[0] for g in selected} == {"退货", "支付"}
    assert all(not g.target for g in selected)
    shards = [{"module_key": m, "uncovered_count": 2} for m in ("orders", "payments", "misc_other")]
    assert len(plan_groups([], scope="", target=0, concurrency=3, api_shards=shards)) == 2
    assert len(plan_groups([], scope="订单", target=0, concurrency=3, api_shards=shards)) == 1


@pytest.mark.parametrize("failure", [False, True])
async def test_parallel_groups_share_inputs_but_not_workdirs(tmp_path, monkeypatch, failure):
    _setup_platform_env(tmp_path, monkeypatch, seed_demo=False)
    monkeypatch.setenv("AQA_CASE_DESIGN_CONCURRENCY", "2")
    with session_scope() as db:
        db.add(ProjectRow(id="demo", code="DEMO", name="并行设计测试"))
        db.flush()
        version = VersionRow(project_id="demo", name="v1", status="active")
        db.add(version)
        db.flush()
        for i, name in enumerate(["订单", "支付"], 1):
            db.add(
                BusinessRuleRow(project_id="demo", code=f"BR-{i:04d}", title=name, module=name, content=name)
            )
        row = AgentTaskRow(project_id="demo", version_id=version.id, workflow="case_design", status="running")
        db.add(row)
        db.flush()
        tid, vid = row.id, version.id

    original = ProjectContextHub.materialize_task_context
    preparations = []
    reviews = []
    barrier = asyncio.Barrier(2)

    def collect(**kwargs):
        preparations.append(kwargs["workdir"])
        return original(**kwargs)

    async def run(task, settings):
        work = Store(task.project.id).session_dir(task.task_id) / "work"
        manifest = await task.prepare_workdir_hook(work)
        ctx = work / ".aqa-context"
        assert Path(manifest["context_dir"]) == ctx
        if task.workflow == "case_review":
            assert "跨组" in task.prompt
            review = json.loads((ctx / "review_input.json").read_text())
            reviews.append(review["cases"])
        else:
            assert "业务模块分工" in task.prompt
            module = task.label.split(" · ")[-1]
            (ctx / "marker").write_text(module)
            await asyncio.wait_for(barrier.wait(), timeout=5)
            assert (ctx / "marker").read_text() == module
            if failure and module == "订单":
                raise RuntimeError("该模块模型异常")
            save = next(t.handler for t in task.mcp_tools if t.name == "save_test_cases")
            case = {
                "title": "权限边界",
                "module": module,
                "dimension": "security",
                "priority": "P1",
                "actor": "staff",
                "steps": ["读取详情"],
                "expectations": [{"id": "E1", "check": "api", "text": "返回 403", "key_values": ["403"]}],
            }
            args = {"test_cases": [case, case, {**case, "actor": "visitor"}]}
            first = await save(args)
            again = await save(args)
            assert json.loads(first["content"][0]["text"])["reused"] == 1
            assert json.loads(again["content"][0]["text"])["reused"] == 3
        return AgentResult(task_id=task.task_id, status="completed", model="fake", num_turns=1)

    monkeypatch.setattr(ProjectContextHub, "materialize_task_context", staticmethod(collect))
    monkeypatch.setattr(runner, "run_agent", run)
    await run_case_design(tid, "demo", vid, None, ["security"], 5, None, defer_review=failure)
    with session_scope() as db:
        row = db.get(AgentTaskRow, tid)
        cases = db.scalars(select(CaseRow).where(CaseRow.version_id == vid)).all()
        assert row.status == ("failed" if failure else "completed"), row.error
        assert len(preparations) == (1 if failure else 2)
        assert len(cases) == len({c.code for c in cases}) == (2 if failure else 4)
        assert set(row.result["created_case_ids"]) == {c.id for c in cases}
        assert sum(g["target"] for g in row.result["module_groups"]) == 5
        if failure:
            assert "该模块模型异常" in row.error and not reviews
            assert row.result["critic_status"] == "deferred"
        else:
            assert len(reviews) == 1
            assert {c["id"] for c in reviews[0]} == {c.id for c in cases}
            assert row.result["turns"] == 3
    reset_engine()


async def test_heal_must_preserve_assertions_before_pytest(tmp_path, monkeypatch):
    point = _tp()
    monkeypatch.setattr(script_trials, "emit_task_event", lambda *args: None)

    async def unexpected(*args):
        pytest.fail("不应启动 pytest")

    tools = script_trials.make_trial_tools(
        task_id="test",
        tp=point,
        filename="test_fix.py",
        ctx_state={"workdir": tmp_path},
        execute=unexpected,
        last_runs={},
        old_refs=analyze_script(GOOD_SCRIPT, point).assertions,
    )
    changed = GOOD_SCRIPT.replace("[2020, 2021]", "[2020]")
    assert analyze_script(changed, point).ok
    for entry in tools:
        result = await entry.handler({"source_code": changed})
        assert result["is_error"] and "断言发生变化" in result["content"][0]["text"]
        denied = await entry.handler({"file_path": "../outside.py"})
        assert denied["is_error"] and "越界" in denied["content"][0]["text"]


def test_schema_collection_parallel_preserves_order(tmp_path, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)

    def collect(**kwargs):
        barrier.wait()
        return {"name": kwargs["db_name"]}

    monkeypatch.setattr(db_schema_collector, "collect_database_schema", collect)
    cfg = SimpleNamespace(databases=["products", "unused", "orders"])
    result = db_schema_collector.collect_project_db_schemas(
        cfg,
        {},
        tmp_path,
        "shop",
        db_filter=["orders", "products"],
    )
    assert [r["name"] for r in result] == ["products", "orders"]


async def test_exploration_checks_each_actor_once(monkeypatch):
    from aqa.workflows import autopilot

    calls = []
    barrier = threading.Barrier(2, timeout=5)

    class Login:
        def __init__(self, cfg):
            pass

        def api_session(self, alias):
            calls.append(alias)
            barrier.wait()
            if alias == "fail":
                raise RuntimeError("模拟登录失败")

    monkeypatch.setattr(autopilot, "AuthManager", Login)
    cfg = SimpleNamespace(id="demo", accounts=[], auth=SimpleNamespace(plugin=None, strategy="json_login"))
    errors = await autopilot._check_exploration_accounts(cfg, ["staff", "fail", "staff"], 2)
    assert sorted(calls) == ["fail", "staff"]
    assert errors == {"fail": "RuntimeError: 模拟登录失败"}


def test_parallel_project_sources_keep_contract_scope(tmp_path, monkeypatch):
    from aqa.context import hub
    from aqa.context.contracts import contract_scope

    barrier = threading.Barrier(2, timeout=5)
    cfg = SimpleNamespace(databases={"db": {}}, environment=SimpleNamespace(base_urls={}, allowed_hosts=[]))

    def collect_map(**kwargs):
        with contract_scope() as current:
            assert current is reader
            barrier.wait()
            return {"apis": []}

    def collect_db(**kwargs):
        barrier.wait()
        return [{"name": "db"}]

    monkeypatch.setattr(hub, "collect_repo_code_map", collect_map)
    monkeypatch.setattr(hub, "collect_project_db_schemas", collect_db)
    with contract_scope() as reader:
        result = hub._collect_sources(cfg, [{"name": "repo"}], "demo", {}, tmp_path / "map", tmp_path / "db")
    assert result == ({"apis": []}, [{"name": "db"}])


@pytest.mark.parametrize("limit", [1, 2, 4])
async def test_design_concurrency_through_dispatcher(tmp_path, monkeypatch, limit):
    """同一业务范围按选定维度分工，在真正的保存工具校验归属，并进行一次联合复核。"""
    from aqa.sandbox_driver.dispatcher import _execute_workflow

    _setup_platform_env(tmp_path, monkeypatch, seed_demo=False)
    dimensions = ["functional", "security", "ux", "integration", "unit"]
    with session_scope() as db:
        db.add(ProjectRow(id="demo", code="DEMO", name="设计测试"))
        db.flush()
        ver = VersionRow(project_id="demo", name="v1", status="active")
        db.add(ver)
        db.flush()
        row = AgentTaskRow(
            project_id="demo", version_id=ver.id, workflow="case_design", status="running",
            payload={"case_design_concurrency": limit, "dimensions": dimensions, "custom_prompt": "只测订单", "target": 9},
        )
        db.add(row)
        db.flush()
        tid = row.id
    barrier = asyncio.Barrier(limit)
    workdirs = set()
    reviews = []

    async def run(task, settings):
        work = Store(task.project.id).session_dir(task.task_id) / "work"
        await task.prepare_workdir_hook(work)
        if task.workflow == "case_review":
            reviews.append(json.loads((work / ".aqa-context/review_input.json").read_text())["cases"])
        else:
            assert task.evidence_subagents == 0
            workdirs.add(work)
            await asyncio.wait_for(barrier.wait(), timeout=4)
            save = next(t.handler for t in task.mcp_tools if t.name == "save_test_cases")
            owned = task.label.split(" · ")[-1].split("、") if limit > 1 else dimensions
            assert "覆盖维度：" + ", ".join(owned) in task.prompt
            case = {
                "title": "订单回读", "priority": "P1", "actor": "staff",
                "steps": ["读取订单"],
                "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
            }
            if limit > 1:
                wrong = next(d for d in dimensions if d not in owned)
                invalid = await save({"test_cases": [{**case, "dimension": wrong}]})
                assert invalid["is_error"] and "主维度" in invalid["content"][0]["text"]
            rows = [{**case, "dimension": d} for d in owned]
            for item in rows:
                if item["dimension"] == "ux":
                    item["steps"] = ["打开订单详情页面"]
                    item["expectations"] = [{"id": "E1", "check": "ui", "text": "显示订单号 123", "key_values": ["123"]}]
            result = await save({"test_cases": rows})
            assert not result.get("is_error")
        return AgentResult(task_id=task.task_id, status="completed", model="fake", num_turns=1)

    monkeypatch.setattr(runner, "run_agent", run)
    await _execute_workflow(tid)
    with session_scope() as db:
        row = db.get(AgentTaskRow, tid)
        assert row.status == "completed", row.error
        assert len(workdirs) == limit
        assert len(reviews) == 1
        assert sorted(c["dimension"] for c in reviews[0]) == sorted(dimensions)
        assert all(c["module"] == "只测订单" for c in reviews[0])
        if limit > 1:
            assert row.result["sharding"]["mode"] == "dimensions"
            assert sum(g["target"] for g in row.result["dimension_groups"]) == 9
    reset_engine()


async def test_subagent_dispatch_is_readonly_bounded_and_scoped(tmp_path):
    from aqa.guard.hooks import GuardPolicy

    policy = GuardPolicy(read_roots=[], write_roots=[tmp_path], cwd=tmp_path, subagent_limit=2)
    hook = policy.make_hook()

    async def blocked(name, args, child=False):
        data = {"tool_name": name, "tool_input": args}
        if child:
            data["agent_id"] = "reader"
        result = await hook(data, None, None)
        return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    dispatch = {"subagent_type": "aqa-evidence", "prompt": "核对订单", "description": "只读"}
    assert await blocked("Agent", {"subagent_type": "general-purpose"})
    assert await blocked("Agent", {**dispatch, "run_in_background": True})
    assert await blocked("Agent", {**dispatch, "model": "other"})
    assert await blocked("Agent", dispatch, child=True)
    assert not await blocked("Read", {"file_path": "ok.md"}, child=True)
    assert await blocked("Read", {"file_path": ".env"}, child=True)
    for name in ["Write", "Edit", "Bash", "mcp__aqa__run_tests", "mcp__aqa__save_test_cases"]:
        assert await blocked(name, {}, child=True)
    assert not await blocked("mcp__aqa__save_test_cases", {})
    results = await asyncio.gather(*(blocked(name, dispatch) for name in ["Task", "Agent", "Agent"]))
    assert results == [False, False, True]
