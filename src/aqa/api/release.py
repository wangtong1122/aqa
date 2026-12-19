"""预览、归档和签核使用同一份发布检查。版本汇总只用于趋势，不替代一次执行的证据。"""

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.version_scope import validate_manifest
from aqa.db.tables import (
    AgentTaskRow,
    RequirementRow,
    RunManifestRow,
    SourceSnapshotRow,
    VersionRow,
)
from aqa.reports import collect_version_stats


def latest_manifest(db: Session, version: VersionRow) -> RunManifestRow | None:
    """不能跳过新建、失败或局部执行的清单，回退到上一次通过的结果。"""
    return db.scalar(
        select(RunManifestRow)
        .filter_by(project_id=version.project_id, version_id=version.id)
        .order_by(RunManifestRow.created_at.desc(), RunManifestRow.id.desc())
        .limit(1)
    )


def _approval_issue(db, version, manifest, latest, stats) -> str:
    if version.is_baseline:
        return "请切换到要发布的子版本，再审批发布。"
    if not manifest:
        return "没有找到测试记录，请先对这个版本运行一次完整测试。"
    if manifest != latest:
        return "已有新的测试计划，请根据最新计划重新检查。"
    if manifest.scope_level != "full" or manifest.scope_type != "version":
        return "本次只检查了部分用例或回归用例。请对整个版本运行一次完整测试。"
    if manifest.status != "completed" or not stats["runs"]:
        return "测试还没全部完成，请检查哪些用例未执行、已跳过或无法继续。"
    if any(
        run.status != "completed"
        or run.build_id != manifest.build_id
        or run.environment != manifest.environment
        for run in stats["runs"]
    ):
        return "请确认测试已完成，并检查测试的软件版本和环境是否与计划一致。"
    if db.scalar(
        select(AgentTaskRow.id)
        .where(
            AgentTaskRow.version_id == version.id,
            AgentTaskRow.workflow.in_(("full_auto", "test_execution")),
            AgentTaskRow.status.in_(("queued", "running")),
        )
        .limit(1)
    ):
        return "当前版本仍有执行任务，请在任务结束后复核"
    # 比较基准是清单冻结时间。执行过程中新增的源码或修改的需求也可能尚未被本轮覆盖。
    if db.scalar(
        select(SourceSnapshotRow.id)
        .where(
            SourceSnapshotRow.version_id == version.id,
            SourceSnapshotRow.created_at > manifest.created_at,
        )
        .limit(1)
    ) or db.scalar(
        select(RequirementRow.id)
        .where(
            RequirementRow.version_id == version.id,
            RequirementRow.updated_at > manifest.created_at,
        )
        .limit(1)
    ):
        return "确定测试范围后，代码或需求发生了变化。请重新运行测试。"
    if stats["gate"]["decision"] not in ("ALLOW", "WARN"):
        return "上线检查未通过，请查看未通过的项目。"
    counts = stats["gate"]["counts"]
    if not counts["planned"] or counts["valid_asserted"] != counts["planned"]:
        return "部分用例缺少有效的测试结果，请重新测试这些用例。"
    return ""


def release_gate(
    db: Session,
    version: VersionRow,
    manifest_id: str | None = None,
    build_id: str | None = None,
    environment: str | None = None,
) -> dict:
    latest = latest_manifest(db, version)
    # 只有完全未指定范围时才默认使用最新清单，避免将历史构建或环境与新清单混用。
    if not (manifest_id or build_id or environment) and latest:
        manifest_id = latest.id
    manifest = validate_manifest(db, version.project_id, version.id, manifest_id, build_id, environment)
    stats = collect_version_stats(
        db,
        version.project_id,
        version.id,
        manifest_id=manifest_id,
        build_id=build_id,
        environment=environment,
        include_layered_coverage=False,
    )
    gate = stats["gate"]
    issue = _approval_issue(db, version, manifest, latest, stats)
    # 同分的两次执行仍是不同证据。归档时只保存摘要，不把日志、输入或截图复制到清单。
    evidence = {
        "version": version.id,
        "manifest": manifest_id,
        "build": stats["stats"]["build_id"],
        "environment": stats["stats"]["environment"],
        "runs": sorted((r.id, r.status) for r in stats["runs"]),
        "results": sorted((r.id, r.outcome, r.script_hash, r.locked_hash) for r in stats["results"]),
        "cases": sorted((c.id, c.version, c.updated_at.isoformat()) for c in stats["cases"]),
        "defects": sorted((d["id"], d["status"], d["severity"]) for d in stats["defects"]),
        "checklist": gate["checklist"],
        "decision": gate["decision"],
        "issue": issue,
    }
    # 先计算摘要再追加携带摘要的检查项，避免把签核证据本身纳入待计算内容。
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    gate["checklist"].append(
        {
            "key": "release_evidence",
            "label": "签核所需的全量执行证据",
            "severity": "info",
            "passed": not issue,
            "detail": issue or "最新全量清单已执行完成",
            "evidence_hash": digest,
        }
    )
    gate.update(
        approval_issue=issue,
        evidence_hash=digest,
        build_id=evidence["build"],
        environment=evidence["environment"],
    )
    return gate
