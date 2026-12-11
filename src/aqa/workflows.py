"""工作流编排：测试用例设计、自动化脚本生成、测试执行 + 自愈 + 失败分诊，以及缺陷复现。

每个工作流就是普通的 Python 流程：确定性步骤（执行、复现、守卫）由平台完成，
需要判断力的步骤交给一次 Agent 会话。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from aqa.agent import prompts
from aqa.agent.runner import AgentResult, AgentTask, run_agent
from aqa.agent.tools import ToolContext, common_tools, design_tools, script_tools
from aqa.config import RuntimeSettings, load_models, load_project
from aqa.execution import format_run_for_agent, run_pytest
from aqa.models import DefectStatus, TestPointStatus
from aqa.store import Store, new_id

READ_TOOLS = ["Read", "Grep", "Glob", "TodoWrite"]
WRITE_TOOLS = ["Read", "Grep", "Glob", "Write", "Edit", "TodoWrite", "Bash"]


@dataclass
class WorkflowReport:
    workflow: str
    project: str
    model: str
    label: str
    tasks: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def save(self, store: Store) -> Path:
        path = store.path("reports", f"{self.workflow}-{new_id('R')}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return path


def _task_summary(result: AgentResult, ctx: ToolContext, **extra) -> dict:
    return {
        "task_id": result.task_id, "status": result.status, "turns": result.num_turns, "duration_ms": result.duration_ms,
        "tool_calls": result.tool_calls, "guard_denials": len(result.guard_denials), "errors": result.errors,
        "saved_test_points": ctx.saved_test_points, "questions": ctx.questions, "submitted": ctx.submitted,
        "healed": ctx.healed, "defects": ctx.defects, "triage": ctx.triage, **extra,
    }


# ---------------------------------------------------------------- 测试用例设计


async def run_design(project_id: str, scope: str, focus: str = "", target: int = 20,
                     model: str | None = None, label: str = "") -> WorkflowReport:
    project = load_project(project_id)
    store = Store(project_id)
    settings = RuntimeSettings()
    alias = load_models().model_for("case_design", model)
    task = AgentTask(
        workflow="case_design", project=project, model=alias, label=label,
        prompt=prompts.CASE_DESIGN_PROMPT.format(project_name=project.name, project_id=project.id, scope=scope,
                                                 focus=focus or "按文档覆盖主要功能，权限与数据隔离优先", target=target),
        system_append=prompts.CASE_DESIGN_SYSTEM, builtin_tools=READ_TOOLS, mcp_tools=[], skills=["test-design"],
        max_turns=settings.max_turns_case_design,
    )
    ctx = ToolContext(project=project, store=store, workdir=store.session_dir(task.task_id) / "work",
                      task_id=task.task_id, workflow=task.workflow, model=alias, label=label)
    task.mcp_tools = common_tools(ctx) + design_tools(ctx)
    result = await run_agent(task, settings)
    report = WorkflowReport("case_design", project_id, alias, label, tasks=[_task_summary(result, ctx, scope=scope)])
    report.save(store)
    return report


# ---------------------------------------------------------------- 自动化脚本生成


async def run_scripting(project_id: str, tp_ids: list[str] | None = None, model: str | None = None,
                        label: str = "", force: bool = False) -> WorkflowReport:
    project = load_project(project_id)
    store = Store(project_id)
    settings = RuntimeSettings()
    alias = load_models().model_for("script_generation", model)
    if tp_ids:
        targets = [store.latest_approved(t) for t in tp_ids]
        missing = [t for t, tp in zip(tp_ids, targets) if tp is None]
        if missing:
            raise ValueError(f"以下测试点没有审核通过的版本: {missing}")
    else:
        targets = [tp for tp in store.list_tps([TestPointStatus.APPROVED]) if force or not store.script_versions(tp.id)]
    report = WorkflowReport("script_generation", project_id, alias, label)
    for tp in targets:
        assert tp is not None
        task = AgentTask(
            workflow="script_generation", project=project, model=alias, label=label,
            prompt=prompts.SCRIPT_GENERATION_PROMPT.format(
                tp_id=tp.id, file_name=f"test_{tp.id.lower().replace('-', '_')}.py",
                tp_json=json.dumps(tp.model_dump(mode="json", exclude={"created_by", "locked_hash"}), ensure_ascii=False, indent=2),
            ),
            system_append=prompts.SCRIPT_GENERATION_SYSTEM.format(max_rounds=settings.script_max_rounds),
            builtin_tools=WRITE_TOOLS, mcp_tools=[], skills=["pytest-script"], max_turns=settings.max_turns_script_generation,
            extra_read_roots=[store.path("runs")],
        )
        ctx = ToolContext(project=project, store=store, workdir=store.session_dir(task.task_id) / "work",
                          task_id=task.task_id, workflow=task.workflow, model=alias, label=label, allowed_tp_ids={tp.id})
        task.mcp_tools = common_tools(ctx) + script_tools(ctx)
        result = await run_agent(task, settings)
        runs = [r for rs in ctx.run_history.values() for r in rs]
        first_pass = bool(runs) and all(o.outcome == "passed" for o in runs[0].outcomes) and bool(runs[0].outcomes)
        pass_round = next((i + 1 for i, r in enumerate(runs) if r.outcomes and all(o.outcome == "passed" for o in r.outcomes)), None)
        report.tasks.append(_task_summary(result, ctx, test_point_id=tp.id, trial_runs=len(runs),
                                          first_pass=first_pass, pass_round=pass_round))
        for defect_id in ctx.defects:
            reproduce_defect(project_id, defect_id, settings.repro_times)
    report.save(store)
    return report


# ---------------------------------------------------------------- 复现


def reproduce_defect(project_id: str, defect_id: str, times: int = 2) -> None:
    """按最新脚本重跑 N 次，全部在同样的预期上失败才进入 QA 确认队列。"""
    store = Store(project_id)
    defect = store.get_defect(defect_id)
    script = store.get_script(defect.test_point_id)
    if script is None:
        defect.status = DefectStatus.NOT_REPRODUCED
        store.save_defect(defect)
        return
    source_run = store.get_run(defect.source_run_id) if defect.source_run_id else None
    original_failed = {
        r["expectation_id"] for o in (source_run.outcomes if source_run else []) for r in o.expectation_results if not r.get("passed")
    }
    reproduced = 0
    for _ in range(times):
        run = run_pytest(project_id, [script[1]], kind="repro")
        defect.repro_run_ids.append(run.id)
        failed = {r["expectation_id"] for o in run.outcomes for r in o.expectation_results if not r.get("passed")}
        if failed and (not original_failed or failed & original_failed):
            reproduced += 1
    defect.repro_passed = reproduced
    defect.status = DefectStatus.PENDING_REVIEW if reproduced == times else DefectStatus.NOT_REPRODUCED
    store.save_defect(defect)


# ---------------------------------------------------------------- 回归执行与失败诊断


async def run_regression(project_id: str, tp_ids: list[str] | None = None, model: str | None = None,
                         label: str = "", triage: bool = True) -> WorkflowReport:
    project = load_project(project_id)
    store = Store(project_id)
    settings = RuntimeSettings()
    alias = load_models().model_for("failure_triage", model)

    scripts: dict[str, Path] = {}
    for tp in store.list_tps([TestPointStatus.APPROVED]):
        if tp_ids and tp.id not in tp_ids:
            continue
        s = store.get_script(tp.id)
        if s:
            scripts[tp.id] = s[1]
    report = WorkflowReport("regression_execution", project_id, alias, label)
    if not scripts:
        report.extra["note"] = "没有可执行的脚本"
        return report

    run = run_pytest(project_id, list(scripts.values()), kind="regression")
    report.extra["run_id"] = run.id
    report.extra["summary"] = run.summary
    failed_tps = sorted({o.test_point_id for o in run.outcomes if o.outcome != "passed" and o.test_point_id})
    report.extra["failed_test_points"] = failed_tps
    if not failed_tps or not triage:
        report.save(store)
        return report

    # 每个失败测试点一次分诊会话：上下文更小，指标也更清楚
    for tp_id in failed_tps:
        task = AgentTask(
            workflow="failure_triage", project=project, model=alias, label=label, prompt="", system_append=prompts.FAILURE_TRIAGE_SYSTEM,
            builtin_tools=WRITE_TOOLS, mcp_tools=[], skills=["triage", "pytest-script"], max_turns=settings.max_turns_failure_triage,
            extra_read_roots=[store.path("runs")],
        )
        work = store.session_dir(task.task_id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(scripts[tp_id], work / scripts[tp_id].name)
        sub_run_text = format_run_for_agent(run.model_copy(update={"outcomes": [o for o in run.outcomes if o.test_point_id == tp_id]}))
        task.prompt = prompts.FAILURE_TRIAGE_PROMPT.format(run_id=run.id, run_dir=store.run_dir(run.id),
                                                           failures=f"### {tp_id}（脚本 {scripts[tp_id].name}）\n{sub_run_text}")
        ctx = ToolContext(project=project, store=store, workdir=work, task_id=task.task_id, workflow=task.workflow,
                          model=alias, label=label, current_run_id=run.id, allowed_tp_ids={tp_id})
        task.mcp_tools = common_tools(ctx) + script_tools(ctx, heal_mode=True)
        result = await run_agent(task, settings)
        report.tasks.append(_task_summary(result, ctx, test_point_id=tp_id))
        for defect_id in ctx.defects:
            reproduce_defect(project_id, defect_id, settings.repro_times)
    report.save(store)
    return report
