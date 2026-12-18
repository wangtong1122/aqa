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
        return "基线仅供汇总，请在实际子版本签核"
    if not manifest:
        return "缺少执行清单，请先执行版本全量测试"
    if manifest != latest:
        return "已有更新的清单，请重新检查"
    if manifest.scope_level != "full" or manifest.scope_type != "version":
        return "本次仅检查部分范围或回归池，请执行版本全量测试"
    if manifest.status != "completed" or not stats["runs"]:
        return "清单尚未完整执行，请核对未执行、跳过和阻塞项"
    if any(
        run.status != "completed"
        or run.build_id != manifest.build_id
        or run.environment != manifest.environment
        for run in stats["runs"]
    ):
        return "执行尚未完成或执行批次与清单的构建、环境不一致"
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
        return "清单冻结后源码或需求有更新，请重新执行"
    if stats["gate"]["decision"] not in ("ALLOW", "WARN"):
        return "门禁未通过，请核对检查项"
    counts = stats["gate"]["counts"]
    if not counts["planned"] or counts["valid_asserted"] != counts["planned"]:
        return "部分条目缺少当前有效证据，请补测"
    return ""


def release_gate(
    db: Session,
    version: VersionRow,
    manifest_id: str | None = None,
    build_id: str | None = None,
    environment: str | None = None,
) -> dict:
    latest = latest_manifest(db, version)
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
