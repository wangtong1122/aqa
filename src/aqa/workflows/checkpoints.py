"""复用已结束流水线的前缀。API 入队和沙箱领取各检查一次，避免排队期间切换版本输入。"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import select

from aqa.db.tables import (
    AgentTaskRow,
    KnowledgeDocRow,
    ProjectRow,
    RequirementRow,
    RunManifestRow,
    SourceSnapshotRow,
    TestRunRow,
    VersionRow,
)


def inputs_digest(db, project_id, version_id):
    project = db.get(ProjectRow, project_id)
    # JSON 的 sort_keys 只排序对象键。列表也要按稳定的 ID 排序，避免查询顺序变化使续跑失效。
    data = {
        "skills": project.agent_skills,
        "project": project.updated_at,
        "sources": sorted(
            db.scalars(select(SourceSnapshotRow.id).where(SourceSnapshotRow.version_id == version_id))
        ),
        "requirements": [
            tuple(r)
            for r in db.execute(
                select(RequirementRow.id, RequirementRow.updated_at, RequirementRow.status)
                .where(RequirementRow.version_id == version_id)
                .order_by(RequirementRow.id)
            )
        ],
        "docs": [
            tuple(r)
            for r in db.execute(
                select(KnowledgeDocRow.id, KnowledgeDocRow.updated_at)
                .where(KnowledgeDocRow.project_id == project_id)
                .order_by(KnowledgeDocRow.id)
            )
        ],
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def checkpoint(db, project_id, version_id, parent_id, start):
    parent = db.get(AgentTaskRow, parent_id)
    version = db.get(VersionRow, version_id)
    if (
        not parent
        or parent.project_id != project_id
        or parent.workflow != "full_auto"
        or parent.version_id != version_id
    ):
        raise ValueError("未找到该版本的全自动流水线")
    if not version or version.project_id != project_id or version.is_baseline or version.status != "active":
        raise ValueError("仅可续跑当前项目的活跃子版本")
    if parent.status not in ("completed", "failed", "cancelled") or not 1 <= start <= 7:
        raise ValueError("请等待原任务结束并选择有效阶段")
    # 从第一阶段重跑不继承产物，允许输入变化或原任务缺少摘要。
    if start == 1:
        return {}
    result = parent.result or {}
    if (parent.payload or {}).get("input_digest") != inputs_digest(db, project_id, version_id):
        raise ValueError("源码包、项目配置、需求或知识库有变化，或旧任务缺少快照，请从阶段 1 开始")
    stages = result.get("stages") or []
    if len(stages) != 7:
        raise ValueError("原任务没有完整阶段记录，请从阶段 1 开始")
    # start 从 1 开始，只校验要复用的前缀。失败阶段本身可以作为重跑起点。
    for idx, stage in enumerate(stages[: start - 1], 1):
        if stage["status"] not in ("completed", "skipped") or (stage.get("metrics") or {}).get(
            "budget_exhausted"
        ):
            raise ValueError(f"阶段 {idx} 未完成或存在告警，请从该阶段或更早开始")
    # 直接进入报告阶段会跳过执行，必须确认旧结果确实来自这份清单对应的构建和环境。
    if start == 7:
        manifest = db.get(RunManifestRow, result["manifest_id"]) if result.get("manifest_id") else None
        run_id = result.get("run_id") or (stages[5].get("metrics") or {}).get("run_id")
        run = db.get(TestRunRow, run_id) if run_id else None
        if (
            not manifest
            or manifest.version_id != version_id
            or manifest.project_id != project_id
            or not run
            or run.status != "completed"
            or run.manifest_id != manifest.id
            or run.version_id != version_id
            or run.project_id != project_id
            or run.build_id != manifest.build_id
            or run.environment != manifest.environment
        ):
            raise ValueError("缺少与原清单、版本、环境和构建对应的已完成执行，请从执行阶段开始")
        return {**result, "run_id": run_id}
    return result
