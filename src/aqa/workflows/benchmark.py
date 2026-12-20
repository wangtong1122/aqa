"""两组模型复用一份业务观测和同一版项目技能，异常组不参与评分。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

from aqa.agent import runner
from aqa.benchmark.blind import blind_prompt, collect, score
from aqa.config import ProjectConfig
from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, ProjectRow
from aqa.project_skills import SkillSet
from aqa.workflows.runtime_bridge import _finish_task, emit_task_event


class Arm(BaseModel):
    model: str = Field(min_length=1, max_length=64)
    prompt: str = Field(default="", max_length=2000)
    project_skills: bool = False


class Comparison(BaseModel):
    arms: list[Arm] = Field(min_length=2, max_length=2)
    workflow: Literal["case_review", "failure_triage", "case_design"] = "case_review"


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


async def evaluate(task_id, project_id, payload):
    try:
        plan = Comparison.model_validate(payload)
        with session_scope() as db:
            project = db.get(ProjectRow, project_id)
            # 使用独立的空环境，模型不能从真实项目凭据、仓库或业务接口获得额外信息。
            cfg = ProjectConfig(
                id=project.id, code=project.code, name=project.name, repos=[], environment={"base_urls": {}}
            )
            skills = SkillSet(skills=project.agent_skills or [])
        emit_task_event(task_id, "started", "正在采集工单、结算与副号绑定的本地业务样本")
        # 两组共用同一次采样，避免重新采集导致业务状态差异混入模型评分。
        samples = await asyncio.to_thread(collect)
        prompt = blind_prompt(samples)
        result = {
            "suite": _digest(json.dumps(samples, sort_keys=True)),
            "workflow": plan.workflow,
            "arms": [],
        }
        with session_scope() as db:
            if db.get(AgentTaskRow, task_id).status not in ("running", "queued"):
                return

        async def evaluate_arm(tag: str, arm: Arm):
            active = skills if arm.project_skills else SkillSet()
            system = "你是业务验收测试员。仅根据给出的观测判断，不调用任何工具。\n" + arm.prompt
            info = {
                "tag": tag,
                "model": arm.model,
                "prompt_hash": _digest(system),
                "skills": {s.name: _digest(s.markdown()) for s in active.for_workflow(plan.workflow)},
            }
            emit_task_event(task_id, "evaluation", f"正在评测 {tag} 组 {arm.model}", info)
            try:
                task = runner.AgentTask(
                    workflow=plan.workflow,
                    project=cfg.model_copy(update={"agent_skills": active}),
                    task_id=f"{task_id}-{tag}",
                    model=arm.model,
                    system_append=system,
                    prompt=prompt,
                    builtin_tools=[],
                    mcp_tools=[],
                    skills=[],
                    max_turns=1,
                )
                response = await runner.run_agent(task)
                info.update(
                    duration_ms=response.duration_ms,
                    cost_usd=response.total_cost_usd,
                    tokens=runner._extract_usage_counts(response.usage)["total_tokens"],
                    upstream=response.upstream_model,
                )
                if response.status != "completed":
                    info["error"] = "模型会话未正常完成"
                else:
                    try:
                        info.update(score(samples, response.result_text))
                    except (ValueError, TypeError, RecursionError):
                        info["error"] = "回答格式错误或样本不完整，未计分"
            except Exception as exc:  # noqa: BLE001 - 一组故障时仍保留另一组测量
                info["error"] = f"调用失败（{type(exc).__name__}）"
            # 任一组先返回都可查看部分结果，最终保持 A、B 的显示顺序。
            result["arms"] = sorted([*result["arms"], info], key=lambda item: item["tag"])
            with session_scope() as db:
                row = db.get(AgentTaskRow, task_id, with_for_update=True)
                if row.status in ("running", "queued"):
                    row.result = result

        await asyncio.gather(*(evaluate_arm(tag, arm) for tag, arm in zip(("A", "B"), plan.arms, strict=True)))
        # 只要有一组未计分，对比就不完整。保留成功组的测量值，避免把调用失败当作零分。
        failed = any("error" in item for item in result["arms"])
        _finish_task(
            task_id, "failed" if failed else "completed", result, error="存在未计分组" if failed else ""
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"评测准备失败（{type(exc).__name__}）")
