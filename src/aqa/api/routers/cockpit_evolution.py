"""质量驾驶舱（按版本）、质量进化中心、版本测试报告与模板、模型路由配置、后台任务与实时 SSE 流。"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote, unquote

import httpx
import yaml
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from aqa.api.deps import (
    assert_project_access,
    get_current_user,
    maybe_encrypt,
    require_admin,
    require_qa,
    resolve_user_from_request,
)
from aqa.api.version_scope import (
    assert_writable_version,
    is_baseline_version,
    scope_contains,
    validate_manifest,
    version_scope,
)
from aqa.common import call_proxy_messages, clip_str
from aqa.config import (
    RuntimeSettings,
    aqa_home,
    config_dir,
    load_models,
    normalize_workflow,
    workspace_root,
)
from aqa.coordination.queue import submit
from aqa.db.auth_hash import decode_access_token
from aqa.db.session import get_session, session_scope, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    DefectPatternRow,
    DefectRow,
    ExplorationSessionRow,
    ProjectMemberRow,
    ProjectRow,
    ReleaseDecisionRow,
    ReportTemplateRow,
    ReviewChecklistRow,
    RunManifestRow,
    TestCaseRow,
    TestReportRow,
    TestRunRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import next_seq_code
from aqa.quality_gates import (
    create_run_manifest,
    manifest_to_view,
    refresh_manifest_summary,
    select_executable_scripts,
)
from aqa.reports import (
    collect_layered_coverage,
    collect_version_stats,
    render_report_docx,
    render_version_report,
)
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.sandbox_driver import cancel_dispatched_task, dispatch_task, get_sandbox_driver
from aqa.secrets import decrypt_value
from aqa.workflows import event_bus, match_case_trace
from aqa.workflows.defects import defect_verification_to_view, start_defect_verification

router = APIRouter(tags=["Cockpit, Evolution, Reports & Models"])


# ---------------------------------------------------------------- 质量驾驶舱（按版本）


_ARTIFACT_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".zip": "application/zip",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".jsonl": "application/x-ndjson; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}


def _resolve_artifact_user(request: Request, db: Session) -> UserRow:
    """鉴权辅助：优先复用请求头/Cookie，兼容 <img>/<video> 标签传入 ?token= JWT。"""
    try:
        return resolve_user_from_request(request, db)
    except HTTPException:
        q_token = (request.query_params.get("token") or "").strip()
        if not q_token:
            raise
        try:
            payload = decode_access_token(q_token)
        except Exception as exc:
            raise HTTPException(status_code=401, detail=f"无效的登录凭证: {exc}") from exc
        user = db.get(UserRow, payload.get("sub"))
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="账号不存在或已禁用")
        return user


def _safe_contained_file(base_dir: Path, rel_path: str) -> Path:
    decoded = unquote(str(rel_path or "")).strip()
    if not decoded or decoded.startswith(("/", "\\")) or "\\" in decoded or "\x00" in decoded:
        raise HTTPException(status_code=400, detail="非法产物路径")
    parts = [p for p in decoded.split("/") if p != ""]
    if any(p in (".", "..") for p in parts):
        raise HTTPException(status_code=400, detail="禁止路径穿越")
    root_resolved = base_dir.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="产物路径超出允许目录") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")
    return target


def _validate_single_segment(seg: str, label: str) -> str:
    decoded = unquote(str(seg or "")).strip()
    if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded or decoded in (".", "..") or "\x00" in decoded:
        raise HTTPException(status_code=400, detail=f"非法{label}")
    return decoded


def _build_trace_info_response(trace_file: Path, download_url: str) -> dict[str, Any]:
    parsed = dissect_trace_zip(trace_file, max_actions=200)
    if not parsed.get("ok"):
        raise HTTPException(status_code=400, detail=str(parsed.get("error") or "Trace 文件解析失败"))
    events = [
        {
            "index": i,
            "api_name": a.get("api_name") or "",
            "selector": a.get("selector") or "",
            "params": a.get("params") or {},
            "duration_ms": a.get("duration_ms"),
            "error": a.get("error") or "",
            "logs": a.get("logs") or [],
        }
        for i, a in enumerate(parsed.get("actions") or [])
    ]
    failed_reqs = parsed.get("failed_requests") or []
    biz_errs = parsed.get("business_errors") or []
    recent_reqs = parsed.get("recent_requests") or []
    return {
        "ok": True,
        "name": trace_file.name,
        "size_bytes": trace_file.stat().st_size,
        "download_url": download_url,
        "events": events,
        "event_count": len(events),
        "failed_action": parsed.get("failed_action"),
        "network_count": len(recent_reqs) + len(failed_reqs),
        "error_count": len(parsed.get("console_errors") or []) + len(parsed.get("page_errors") or []) + len(failed_reqs) + len(biz_errs),
        "console_errors": parsed.get("console_errors") or [],
        "page_errors": parsed.get("page_errors") or [],
        "failed_requests": failed_reqs,
        "business_errors": biz_errs,
        "dom_alerts": parsed.get("dom_alerts") or {},
        "triage_hint": parsed.get("triage_hint") or "",
        "truncated": bool(parsed.get("truncated")),
    }


@router.get("/projects/{project_id}/artifacts/run/{exec_run_id}/{rel_path:path}")
def get_run_artifact_file(
    project_id: str,
    exec_run_id: str,
    rel_path: str,
    request: Request,
    db: Session = Depends(get_session),
) -> FileResponse:
    """受控读取单次 pytest 运行产物（截图/视频/Trace/DOM/http.jsonl），严格防路径穿越。"""
    user = _resolve_artifact_user(request, db)
    assert_project_access(db, user, project_id)
    safe_rid = _validate_single_segment(exec_run_id, "运行 ID")
    base_dir = workspace_root() / project_id / "runs" / safe_rid
    target = _safe_contained_file(base_dir, rel_path)
    media_type = _ARTIFACT_MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(
        str(target), media_type=media_type, filename=target.name,
        content_disposition_type="inline" if media_type.startswith("video/") else "attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/projects/{project_id}/artifacts/trace-info/{exec_run_id}/{rel_path:path}")
def get_run_trace_info(
    project_id: str,
    exec_run_id: str,
    rel_path: str,
    request: Request,
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """离线解析运行目录中的 Playwright trace.zip，返回脱敏动作时间线与下载链接。"""
    user = _resolve_artifact_user(request, db)
    assert_project_access(db, user, project_id)
    safe_rid = _validate_single_segment(exec_run_id, "运行 ID")
    base_dir = workspace_root() / project_id / "runs" / safe_rid
    target = _safe_contained_file(base_dir, rel_path)
    dl_url = f"/api/v1/projects/{quote(project_id)}/artifacts/run/{quote(safe_rid)}/{quote(unquote(rel_path), safe='/')}"
    return _build_trace_info_response(target, dl_url)


@router.get("/projects/{project_id}/artifacts/exploration/{session_id}/{rel_path:path}")
def get_exploration_artifact_file(
    project_id: str,
    session_id: str,
    rel_path: str,
    request: Request,
    db: Session = Depends(get_session),
) -> FileResponse:
    """受控读取自主探索会话产物（截图/视频/Trace/http.jsonl），严格防路径穿越。"""
    user = _resolve_artifact_user(request, db)
    assert_project_access(db, user, project_id)
    safe_sid = _validate_single_segment(session_id, "会话 ID")
    row = db.get(ExplorationSessionRow, safe_sid)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="探索会话不存在")
    base_dir = storage_root() / project_id / row.version_id / "explorations" / safe_sid
    target = _safe_contained_file(base_dir, rel_path)
    media_type = _ARTIFACT_MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(
        str(target), media_type=media_type, filename=target.name,
        content_disposition_type="inline" if media_type.startswith("video/") else "attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/projects/{project_id}/artifacts/exploration-trace-info/{session_id}/{rel_path:path}")
def get_exploration_trace_info(
    project_id: str,
    session_id: str,
    rel_path: str,
    request: Request,
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """离线解析自主探索会话中的 Playwright trace.zip，返回脱敏动作时间线与下载链接。"""
    user = _resolve_artifact_user(request, db)
    assert_project_access(db, user, project_id)
    safe_sid = _validate_single_segment(session_id, "会话 ID")
    row = db.get(ExplorationSessionRow, safe_sid)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="探索会话不存在")
    base_dir = storage_root() / project_id / row.version_id / "explorations" / safe_sid
    target = _safe_contained_file(base_dir, rel_path)
    dl_url = f"/api/v1/projects/{quote(project_id)}/artifacts/exploration/{quote(safe_sid)}/{quote(unquote(rel_path), safe='/')}"
    return _build_trace_info_response(target, dl_url)


@router.get("/projects/{project_id}/manifests/{manifest_id}")
def get_run_manifest(
    project_id: str,
    manifest_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """查询指定不可变必测清单及条目明细。"""
    assert_project_access(db, user, project_id)
    m = db.get(RunManifestRow, manifest_id)
    if not m or m.project_id != project_id:
        raise HTTPException(status_code=404, detail="必测清单不存在")
    return manifest_to_view(db, m)


@router.get("/projects/{project_id}/versions/{version_id}/coverage")
def get_layered_coverage(
    project_id: str,
    version_id: str,
    manifest_id: str | None = None,
    build_id: str | None = None,
    environment: str | None = None,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """查询指定版本（或清单/构建）的 4 层接口覆盖率（设计提及 / 真实访问 / 断言命中 / 断言通过）。"""
    assert_project_access(db, user, project_id)
    v = db.get(VersionRow, version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    validate_manifest(db, project_id, version_id, manifest_id, build_id, environment)
    return collect_layered_coverage(
        db,
        project_id,
        version_id,
        manifest_id=manifest_id,
        build_id=build_id,
        environment=environment,
    )


@router.get("/projects/{project_id}/cockpit")
def get_cockpit(
    project_id: str,
    version_id: str | None = None,
    manifest_id: str | None = None,
    build_id: str | None = None,
    environment: str | None = None,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    proj = assert_project_access(db, user, project_id)
    versions = db.scalars(
        select(VersionRow)
        .where(VersionRow.project_id == project_id)
        .order_by(VersionRow.is_baseline.desc(), VersionRow.created_at.desc())
    ).all()
    if version_id and not any(v.id == version_id for v in versions):
        raise HTTPException(404, "版本不存在")
    if not versions:
        return {"project": {"id": proj.id, "name": proj.name}, "version": None, "versions": []}
    target_v = next((v for v in versions if v.id == version_id), versions[0])
    validate_manifest(db, project_id, target_v.id, manifest_id, build_id, environment)
    ctx = collect_version_stats(
        db,
        project_id,
        target_v.id,
        manifest_id=manifest_id,
        build_id=build_id,
        environment=environment,
    )
    cases = ctx["cases"]
    latest = ctx["latest_result_by_case"]

    # 5 维质量雷达图（按维度统计已审核通过用例的执行通过率与覆盖数）
    dim_labels = {"functional": "功能测试", "ux": "交互体验", "unit": "规则/单元", "security": "安全与权限", "integration": "多端集成"}
    radar = []
    for dim, label in dim_labels.items():
        sub = [c for c in cases if c.dimension == dim]
        approved = [c for c in sub if c.status == "approved"]
        passed = [c for c in approved if ctx["case_state"].get(c.id) == "passed"]
        pct = round(100.0 * len(passed) / len(sub), 1) if sub else 0.0
        radar.append({"dimension": dim, "label": label, "total": len(sub), "approved": len(approved), "passed": len(passed), "score": pct})

    # 高风险业务热点 Top 10（按模块聚合：未修复缺陷权重 + 失败用例 + 规则待复审）
    mod_risk: dict[str, dict[str, Any]] = {}
    for c in cases:
        m = c.module or "未分类模块"
        entry = mod_risk.setdefault(m, {"module": m, "cases": 0, "failed": 0, "rule_changed": 0, "open_defects": 0, "score": 0.0})
        entry["cases"] += 1
        if c.status == "rule_changed":
            entry["rule_changed"] += 1
        if c.id in latest and latest[c.id].outcome != "passed":
            entry["failed"] += 1
    case_mod = {c.id: (c.module or "未分类模块") for c in cases}
    for d in ctx["defects"]:
        if d["status"] in ("open", "pending_confirm"):
            # 从原行取 module
            m = "未分类模块"
            for c in cases:
                if c.code == d["test_case_code"]:
                    m = case_mod[c.id]
                    break
            entry = mod_risk.setdefault(m, {"module": m, "cases": 0, "failed": 0, "rule_changed": 0, "open_defects": 0, "score": 0.0})
            entry["open_defects"] += 1
            entry["score"] += 35.0 if d["severity"] == "critical" else (20.0 if d["severity"] == "major" else 8.0)
    for entry in mod_risk.values():
        entry["score"] = min(100.0, round(entry["score"] + entry["failed"] * 12.0 + entry["rule_changed"] * 8.0, 1))
        entry["level"] = "CRITICAL" if entry["score"] >= 70 else ("HIGH" if entry["score"] >= 45 else ("MEDIUM" if entry["score"] >= 20 else "LOW"))
    top_risks = sorted(mod_risk.values(), key=lambda x: x["score"], reverse=True)[:10]

    # 跨子版本趋势（最多最近 8 个版本；基线版本本身不作为趋势点）
    version_trend = []
    sub_versions = [v for v in versions if not getattr(v, "is_baseline", False)]
    for v in reversed(sub_versions[:8]):
        vs = collect_version_stats(db, project_id, v.id, include_layered_coverage=False)
        version_trend.append(
            {
                "version_id": v.id, "version_name": v.name, "quality_score": vs["gate"]["quality_score"],
                "decision": vs["gate"]["decision"], "defects_total": vs["stats"]["defects_total"],
                "defects_open": vs["stats"]["defects_open"], "critical": vs["stats"]["sev"]["critical"],
                "major": vs["stats"]["sev"]["major"], "reg_pass_rate": vs["stats"]["reg_pass_rate_num"],
            }
        )

    recent_runs = [
        {"id": r.id, "kind": r.kind, "status": r.status, "summary": r.summary or {},
         "triggered_by": r.triggered_by, "started_at": r.started_at.isoformat()}
        for r in ctx["runs"][:10]
    ]

    return {
        "project": {"id": proj.id, "code": proj.code, "name": proj.name},
        "version": {"id": target_v.id, "name": target_v.name, "status": target_v.status},
        "versions": [{"id": v.id, "name": v.name, "status": v.status} for v in versions],
        "stats": ctx["stats"],
        "gate": ctx["gate"],
        "layered_coverage": ctx.get("layered_coverage"),
        "radar": radar,
        "top_risks": top_risks,
        "version_trend": version_trend,
        "recent_runs": recent_runs,
        "usage": _aggregate_usage(project_id),
    }


# ---------------------------------------------------------------- 质量进化中心


class PatternIn(BaseModel):
    title: str
    defect_type: str = "其他"
    severity: str = "major"
    symptom: str = ""
    root_cause_pattern: str = ""
    prevention_rule: str = ""


class ReleaseDecisionIn(BaseModel):
    version_id: str
    manifest_id: str | None = None
    build_id: str | None = None
    environment: str | None = None
    summary: str = ""


@router.get("/projects/{project_id}/evolution")
def get_evolution(project_id: str, version_id: str | None = None,
                  user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    patterns = db.scalars(
        select(DefectPatternRow).where(DefectPatternRow.project_id == project_id).order_by(DefectPatternRow.occurrence_count.desc())
    ).all()
    versions = db.scalars(
        select(VersionRow)
        .where(VersionRow.project_id == project_id)
        .order_by(VersionRow.is_baseline.desc(), VersionRow.created_at.desc())
    ).all()
    if version_id and not any(v.id == version_id for v in versions):
        raise HTTPException(404, "版本不存在")
    target_v = next((v for v in versions if v.id == version_id), versions[0] if versions else None)
    decisions = db.scalars(
        select(ReleaseDecisionRow).where(ReleaseDecisionRow.project_id == project_id).order_by(ReleaseDecisionRow.created_at.desc()).limit(20)
    ).all()
    v_name = {v.id: v.name for v in versions}
    current_gate = collect_version_stats(db, project_id, target_v.id, include_layered_coverage=False)["gate"] if target_v else None
    trend = []
    sub_versions = [v for v in versions if not getattr(v, "is_baseline", False)]
    for v in reversed(sub_versions[:8]):
        vs = collect_version_stats(db, project_id, v.id, include_layered_coverage=False)
        trend.append({
            "version_name": v.name, "quality_score": vs["gate"]["quality_score"],
            "defects_total": vs["stats"]["defects_total"], "fp_rate": vs["stats"]["fp_rate_num"],
            "cases_approved": vs["stats"]["cases_approved"], "regression_total": vs["stats"]["regression_total"],
        })
    return {
        "patterns": [
            {"id": p.id, "title": p.title, "defect_type": p.defect_type, "severity": p.severity,
             "symptom": p.symptom, "root_cause_pattern": p.root_cause_pattern, "prevention_rule": p.prevention_rule,
             "occurrence_count": p.occurrence_count, "linked_defect_ids": p.linked_defect_ids or []}
            for p in patterns
        ],
        "current_gate": current_gate,
        "decisions": [
            {"id": d.id, "version_id": d.version_id, "version_name": v_name.get(d.version_id, ""),
             "manifest_id": d.manifest_id, "scope_level": d.scope_level or "full",
             "decision": d.decision, "quality_score": d.quality_score, "checklist": d.checklist or [],
             "blocking_defect_ids": d.blocking_defect_ids or [], "summary": d.summary,
             "created_by": d.created_by, "created_at": d.created_at.isoformat()}
            for d in decisions
        ],
        "trend": trend,
    }


@router.post("/projects/{project_id}/evolution/patterns")
def create_pattern(project_id: str, body: PatternIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = DefectPatternRow(project_id=project_id, **body.model_dump())
    db.add(row)
    db.commit()
    return {"id": row.id, "title": row.title}


class PromotePatternReq(BaseModel):
    target: str = Field(pattern="^(rule|checklist)$")


@router.post("/projects/{project_id}/evolution/patterns/{pattern_id}/promote")
def promote_pattern(
    project_id: str, pattern_id: str, body: PromotePatternReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict[str, Any]:
    """将历史避坑记录一键转为正式业务规则，或追加到默认用例评审检查清单中。"""
    assert_project_access(db, user, project_id)
    pat = db.get(DefectPatternRow, pattern_id)
    if not pat or pat.project_id != project_id:
        raise HTTPException(status_code=404, detail="历史避坑记录不存在")

    if body.target == "rule":
        next_code = next_seq_code(db, BusinessRuleRow, project_id, "BR")
        cat = "permission" if "越权" in pat.defect_type else ("validation" if "校验" in pat.defect_type else "business")
        content = pat.prevention_rule or f"防范「{pat.defect_type}」：{pat.root_cause_pattern or pat.symptom}"
        rule = BusinessRuleRow(
            project_id=project_id, code=next_code, title=pat.title[:200],
            module="", surface_code="", category=cat, content=content,
            trace={"from_pattern_id": pat.id, "defect_type": pat.defect_type},
            status="active", source="evolution", updated_by=user.username,
        )
        db.add(rule)
        db.commit()
        return {"target": "rule", "id": rule.id, "code": rule.code, "title": rule.title}

    # target == "checklist"
    cl = db.scalar(
        select(ReviewChecklistRow)
        .where((ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None)))
        .order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
    )
    if not cl or cl.project_id is None:
        base_items = list(cl.items or []) if cl else []
        cl = ReviewChecklistRow(
            project_id=project_id,
            name="项目默认评审检查清单",
            description="基于默认标准并融合本项目历史避坑经验",
            prompt_instructions=cl.prompt_instructions if cl else "",
            items=base_items,
            is_default=True,
        )
        db.add(cl)
        db.flush()
    items = list(cl.items or [])
    new_item = {
        "id": f"chk-pat-{len(items) + 1}",
        "title": f"防复发：{pat.title[:48]}",
        "rule": pat.prevention_rule or f"核对用例是否覆盖「{pat.defect_type}」场景：{pat.symptom[:120]}",
        "severity": "blocking" if pat.severity in ("critical", "major") else "advisory",
        "enabled": True,
    }
    items.append(new_item)
    cl.items = items
    db.commit()
    return {"target": "checklist", "checklist_id": cl.id, "checklist_name": cl.name, "item": new_item}


@router.post("/projects/{project_id}/evolution/release-check")
def record_release_decision(project_id: str, body: ReleaseDecisionIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    v = db.get(VersionRow, body.version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    validate_manifest(db, project_id, v.id, body.manifest_id, body.build_id, body.environment)
    gate = collect_version_stats(
        db,
        project_id,
        v.id,
        manifest_id=body.manifest_id,
        build_id=body.build_id,
        environment=body.environment,
    )["gate"]
    row = ReleaseDecisionRow(
        project_id=project_id,
        version_id=v.id,
        manifest_id=gate.get("manifest_id"),
        scope_level=gate.get("scope_level") or "full",
        decision=gate["decision"],
        quality_score=gate["quality_score"],
        checklist=gate["checklist"],
        blocking_defect_ids=gate["blocking_defect_ids"],
        summary=body.summary or gate["summary"],
        created_by=user.username,
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id,
        "decision": row.decision,
        "scope_level": row.scope_level,
        "manifest_id": row.manifest_id,
        "quality_score": row.quality_score,
        "summary": row.summary,
    }


# ---------------------------------------------------------------- 测试报告模板与版本报告


class ReportTemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    template_md: str = Field(min_length=10)
    is_default: bool = False


class GenerateReportReq(BaseModel):
    template_id: str | None = None
    title: str = ""
    manifest_id: str | None = None
    build_id: str | None = None
    environment: str | None = None


@router.get("/projects/{project_id}/report-templates")
def list_report_templates(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    rows = db.scalars(
        select(ReportTemplateRow)
        .where((ReportTemplateRow.project_id == project_id) | (ReportTemplateRow.project_id.is_(None)))
        .order_by(ReportTemplateRow.project_id.desc(), ReportTemplateRow.is_default.desc())
    ).all()
    return [{"id": r.id, "project_id": r.project_id, "name": r.name, "description": r.description,
             "template_md": r.template_md, "is_default": r.is_default} for r in rows]


@router.post("/projects/{project_id}/report-templates")
def create_report_template(project_id: str, body: ReportTemplateIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = ReportTemplateRow(project_id=project_id, **body.model_dump())
    db.add(row)
    db.commit()
    return {"id": row.id, "name": row.name}


@router.put("/projects/{project_id}/report-templates/{tpl_id}")
def update_report_template(project_id: str, tpl_id: str, body: ReportTemplateIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(ReportTemplateRow, tpl_id)
    if not row or (row.project_id is not None and row.project_id != project_id):
        raise HTTPException(status_code=404, detail="模板不存在")
    for k, v in body.model_dump().items():
        setattr(row, k, v)
    db.commit()
    return {"id": row.id, "name": row.name}


@router.get("/projects/{project_id}/versions/{version_id}/reports")
def list_reports(project_id: str, version_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = select(TestReportRow).where(TestReportRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(TestReportRow.version_id.in_(scope))
    rows = db.scalars(stmt.order_by(TestReportRow.created_at.desc())).all()
    return [
        {"id": r.id, "title": r.title, "template_id": r.template_id, "stats": r.stats or {},
         "content_md": r.content_md, "created_by": r.created_by, "created_at": r.created_at.isoformat()}
        for r in rows
    ]


@router.post("/projects/{project_id}/versions/{version_id}/reports/generate")
def generate_report(
    project_id: str,
    version_id: str,
    body: GenerateReportReq,
    background: bool = False,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict:
    proj = assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    from aqa.coordination.queue import enqueue, mode

    validate_manifest(db, project_id, version_id, body.manifest_id, body.build_id, body.environment)
    if background and mode() != "local":
        task = AgentTaskRow(
            project_id=project_id,
            version_id=version_id,
            workflow="report",
            payload=body.model_dump(),
            created_by=user.username,
        )
        db.add(task)
        enqueue(db, task)
        db.commit()
        return {"task_id": task.id, "status": "queued"}
    rep = build_report(db, proj, ver, body, user.username)
    db.add(rep)
    db.commit()
    return {
        "id": rep.id,
        "title": rep.title,
        "content_md": rep.content_md,
        "stats": rep.stats,
        "created_at": rep.created_at.isoformat(),
    }


def build_report(db, proj, ver, body, actor):
    project_id, version_id = proj.id, ver.id
    validate_manifest(db, project_id, version_id, body.manifest_id, body.build_id, body.environment)
    tpl = (
        db.get(ReportTemplateRow, body.template_id)
        if body.template_id
        else db.scalar(
            select(ReportTemplateRow)
            .where((ReportTemplateRow.project_id == project_id) | (ReportTemplateRow.project_id.is_(None)))
            .order_by(ReportTemplateRow.project_id.desc(), ReportTemplateRow.is_default.desc())
        )
    )
    if body.template_id and (not tpl or tpl.project_id not in (None, proj.id)):
        raise HTTPException(404, "模板不存在")
    md_text, html_text, stats = render_version_report(
        db,
        proj,
        ver,
        tpl.template_md if tpl else None,
        manifest_id=body.manifest_id,
        build_id=body.build_id,
        environment=body.environment,
    )
    rep = TestReportRow(
        project_id=project_id,
        version_id=version_id,
        template_id=tpl.id if tpl else None,
        title=clip_str(body.title or f"{proj.name} · {ver.name} 版本测试报告", 256),
        content_md=md_text,
        content_html=html_text,
        stats=stats,
        created_by=actor,
    )
    return rep


@router.get("/projects/{project_id}/versions/{version_id}/reports/{report_id}/export")
def export_report(
    project_id: str, version_id: str, report_id: str, format: str = "html",
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    rep = db.get(TestReportRow, report_id)
    if not rep or rep.project_id != project_id or not scope_contains(scope, rep.version_id):
        raise HTTPException(status_code=404, detail="报告不存在")
    if format == "md":
        return PlainTextResponse(rep.content_md, media_type="text/markdown; charset=utf-8")
    if format == "docx":
        raw_docx = render_report_docx(rep.content_md, title=rep.title)
        fname = quote(f"{rep.title}.docx")
        return Response(
            content=raw_docx,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
        )
    return Response(content=rep.content_html, media_type="text/html; charset=utf-8")


# ---------------------------------------------------------------- 模型路由配置 & 后台任务 SSE


class ModelsRoutePatch(BaseModel):
    routes: dict[str, str]
    models: dict[str, dict[str, Any]] | None = None
    provider_keys: dict[str, str] | None = None
    clear_provider_keys: list[str] | None = None


def _mask_secret(raw_val: str | None) -> str:
    if not raw_val or not str(raw_val).strip():
        return ""
    s = str(raw_val).strip()
    try:
        plain = decrypt_value(s)
    except Exception:  # noqa: BLE001
        return "已加密保存"
    if len(plain) <= 6:
        return "****"
    if len(plain) <= 10:
        return f"{plain[:2]}****{plain[-2:]}"
    return f"{plain[:4]}****{plain[-4:]}"


def _sanitize_provider(p: dict[str, Any]) -> dict[str, Any]:
    ptype = str(p.get("type") or "openai")
    inline_key = p.get("app_id") if ptype == "cangqiong" else p.get("api_key")
    env_name = str((p.get("app_id_env") if ptype == "cangqiong" else p.get("api_key_env")) or "")
    has_env = bool(env_name and os.environ.get(env_name, "").strip())
    return {
        "type": ptype,
        "key_env": env_name,
        "has_inline_key": bool(inline_key and str(inline_key).strip()),
        "has_env_key": has_env,
        "has_key": bool((inline_key and str(inline_key).strip()) or has_env),
        "key_masked": _mask_secret(inline_key) if inline_key else "",
    }


def _sanitize_model(m: dict[str, Any], providers_info: dict[str, dict[str, Any]]) -> dict[str, Any]:
    prov = str(m.get("provider") or "")
    inline_key = m.get("api_key")
    env_name = str(m.get("api_key_env") or "")
    has_env = bool(env_name and os.environ.get(env_name, "").strip())
    prov_info = providers_info.get(prov) or {}
    return {
        "provider": prov,
        "protocol": str(m.get("protocol") or "openai_chat"),
        "upstream_url": str(m.get("upstream_url") or ""),
        "upstream_model": str(m.get("upstream_model") or ""),
        "enable_thinking": bool(m.get("enable_thinking", False)),
        "supports_vision": bool(m.get("supports_vision", False)),
        "api_key_env": env_name,
        "has_api_key": bool(inline_key and str(inline_key).strip()),
        "has_env_key": has_env,
        "api_key_masked": _mask_secret(inline_key) if inline_key else "",
        "provider_has_key": bool(prov_info.get("has_key")),
    }


def _aggregate_usage(project_id: str | None = None) -> dict[str, Any]:
    usage_file = aqa_home() / ".aqa" / "usage" / "usage.jsonl"
    by_model: dict[str, dict[str, int]] = {}
    total_in = total_out = total_reqs = 0
    if usage_file.exists():
        for line in usage_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if project_id and rec.get("project") and rec.get("project") != project_id:
                continue
            m = rec.get("model_alias") or "unknown"
            entry = by_model.setdefault(m, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
            entry["requests"] += 1
            entry["input_tokens"] += int(rec.get("input_tokens") or 0)
            entry["output_tokens"] += int(rec.get("output_tokens") or 0)
            total_reqs += 1
            total_in += int(rec.get("input_tokens") or 0)
            total_out += int(rec.get("output_tokens") or 0)
    return {"requests": total_reqs, "input_tokens": total_in, "output_tokens": total_out, "by_model": by_model}


@router.get("/models")
def get_models_config(_: UserRow = Depends(get_current_user)) -> dict[str, Any]:
    load_models.cache_clear()
    cfg = load_models()
    settings = RuntimeSettings()
    proxy_ok = False
    try:
        proxy_ok = httpx.get(f"{settings.proxy_url.rstrip('/')}/health", timeout=2.0).status_code == 200
    except Exception:  # noqa: BLE001
        proxy_ok = False
    providers_info = {k: _sanitize_provider(v) for k, v in cfg.providers.items()}
    models_info = {k: _sanitize_model(v, providers_info) for k, v in cfg.models.items()}
    return {
        "proxy_url": settings.proxy_url, "proxy_healthy": proxy_ok,
        "providers": providers_info,
        "models": models_info, "routes": cfg.routes, "usage": _aggregate_usage(),
    }


def _publish_text(target: Path, content: str) -> None:
    """在目标目录原子替换，避免读到一半的模型配置或技能文件。"""
    with NamedTemporaryFile(dir=target.parent, delete=False, mode="w", encoding="utf-8") as fp:
        tmp = Path(fp.name)
        try:
            fp.write(content)
            fp.flush()
            # 保留已有文件的读取权限，开发机上的 Docker worker 可能与 API 使用不同 UID。
            if target.exists():
                tmp.chmod(target.stat().st_mode & 0o777)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)


@router.put("/models")
def update_models_config(body: ModelsRoutePatch, _: UserRow = Depends(require_admin)) -> dict[str, Any]:
    target = config_dir() / "models.yaml"
    if not target.exists():
        example = config_dir() / "models.example.yaml"
        raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    else:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))

    providers: dict[str, dict[str, Any]] = raw.setdefault("providers", {})
    existing_models: dict[str, dict[str, Any]] = raw.get("models") or {}

    # 1. 更新平台级共享密钥（加密为 enc:v1:... 落盘）
    if body.clear_provider_keys:
        for pname in body.clear_provider_keys:
            p = providers.get(pname)
            if p:
                p.pop("app_id" if p.get("type") == "cangqiong" else "api_key", None)
    if body.provider_keys:
        for pname, secret_val in body.provider_keys.items():
            if not secret_val or not secret_val.strip():
                continue
            p = providers.get(pname)
            if not p:
                continue
            field_name = "app_id" if p.get("type") == "cangqiong" else "api_key"
            p[field_name] = maybe_encrypt(secret_val.strip())

    # 2. 更新模型清单（保留未重填的已有加密 api_key，永不把前端只读脱敏字段写回 YAML）
    if body.models is not None:
        cleaned_models: dict[str, dict[str, Any]] = {}
        for alias, m in body.models.items():
            prev = existing_models.get(alias) or {}
            prov_name = str(m.get("provider") or prev.get("provider") or "local-openai").strip()
            protocol = str(m.get("protocol") or prev.get("protocol") or "openai_chat").strip()
            if prov_name not in providers:
                providers[prov_name] = {
                    "type": "anthropic" if protocol == "anthropic_messages" else "openai",
                }
            # 确保 protocol 与 provider 类型一致，避免 Proxy 校验失败
            ptype = providers[prov_name].get("type")
            protocol = "anthropic_messages" if ptype == "anthropic" else "openai_chat"

            entry: dict[str, Any] = {
                "provider": prov_name,
                "protocol": protocol,
                "upstream_url": str(m.get("upstream_url") or "").strip(),
                "upstream_model": str(m.get("upstream_model") or "").strip(),
                "enable_thinking": bool(m.get("enable_thinking", False)),
                "supports_vision": bool(m.get("supports_vision", prev.get("supports_vision", False))),
            }
            api_key_env = str(m.get("api_key_env") or "").strip()
            if api_key_env:
                entry["api_key_env"] = api_key_env

            new_key = str(m.get("api_key") or "").strip()
            clear_key = bool(m.get("clear_api_key"))
            if new_key:
                entry["api_key"] = maybe_encrypt(new_key)
            elif not clear_key and prev.get("api_key"):
                entry["api_key"] = prev["api_key"]

            cleaned_models[alias] = entry
        raw["models"] = cleaned_models

    # 仅保留指向有效模型的路由；若无 default 但已配模型，自动把首个模型设为默认兜底
    models_dict = raw.get("models") or {}
    valid_aliases = set(models_dict.keys())
    routes = {normalize_workflow(k): v for k, v in (body.routes or {}).items() if normalize_workflow(k) and v in valid_aliases}
    if "default" not in routes and models_dict:
        routes["default"] = next(iter(models_dict.keys()))
    raw["routes"] = routes

    _publish_text(target, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
    load_models.cache_clear()
    providers_info = {k: _sanitize_provider(v) for k, v in providers.items()}
    models_info = {k: _sanitize_model(v, providers_info) for k, v in (raw.get("models") or {}).items()}
    return {"ok": True, "routes": raw["routes"], "models": models_info, "providers": providers_info}


class ModelPingReq(BaseModel):
    model_alias: str


@router.post("/models/test")
def test_model_connection(body: ModelPingReq, _: UserRow = Depends(require_admin)) -> dict[str, Any]:
    """通过模型连接服务向指定模型发送极简探测请求，验证可用性与响应耗时。"""
    t0 = time.monotonic()
    try:
        data = call_proxy_messages(
            messages=[{"role": "user", "content": "请回复 OK"}],
            model=body.model_alias,
            workflow="ping",
            project_id="system",
            task_id="ping",
            max_tokens=16,
            timeout_s=25.0,
        )
        ms = round((time.monotonic() - t0) * 1000)
        blocks = data.get("content") or []
        txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        return {"ok": True, "status_code": 200, "latency_ms": ms, "preview": txt[:120], "error": ""}
    except httpx.HTTPStatusError as exc:
        ms = round((time.monotonic() - t0) * 1000)
        return {"ok": False, "status_code": exc.response.status_code, "latency_ms": ms, "preview": "", "error": exc.response.text[:260]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status_code": 0, "latency_ms": round((time.monotonic() - t0) * 1000), "preview": "", "error": str(exc)}


# ---------------------------------------------------------------- AI 测试规范（Skills）在线管理

SKILL_META: dict[str, dict[str, str]] = {
    "test-design": {"name": "测试用例生成规范", "desc": "指导 AI 按功能、交互体验、规则单元、安全权限、多端集成 5 个维度设计用例与优先级。"},
    "case-review": {"name": "测试用例评审规范", "desc": "指导 AI 对照业务规则与检查清单逐条挑刺、指出漏测场景并给出修订建议。"},
    "pytest-script": {"name": "自动化脚本编写规范", "desc": "约束 AI 编写接口/页面自动化脚本时必须包含数据准备、数据清理与完整断言校验。"},
    "triage": {"name": "失败原因分析规范", "desc": "指导 AI 区分产品缺陷、脚本问题、环境波动和预期过期，减少误报。"},
    "exploration": {"name": "AI 自主逛页面规范", "desc": "约束 AI 在真实浏览器里按探索目标点击巡检、记录截图与报错，避免误删数据。"},
}


@router.get("/skills")
def list_skills(_: UserRow = Depends(get_current_user)) -> list[dict[str, Any]]:
    base = aqa_home() / "skills"
    out: list[dict[str, Any]] = []
    for sid, meta in SKILL_META.items():
        fp = base / sid / "SKILL.md"
        content = fp.read_text(encoding="utf-8") if fp.exists() else ""
        out.append({"id": sid, "name": meta["name"], "desc": meta["desc"], "content": content, "exists": fp.exists()})
    return out


class SkillUpdateReq(BaseModel):
    content: str = Field(min_length=10)


@router.put("/skills/{skill_id}")
def update_skill(skill_id: str, body: SkillUpdateReq, _: UserRow = Depends(require_admin)) -> dict[str, Any]:
    if skill_id not in SKILL_META:
        raise HTTPException(status_code=404, detail="未找到对应的测试规范")
    fp = aqa_home() / "skills" / skill_id / "SKILL.md"
    fp.parent.mkdir(parents=True, exist_ok=True)
    _publish_text(fp, body.content)
    return {"id": skill_id, "name": SKILL_META[skill_id]["name"], "saved": True, "length": len(body.content)}


# ---------------------------------------------------------------- CI / 提测 Webhook 触发入口

class WebhookTriggerReq(BaseModel):
    project_id: str
    version_id: str | None = None
    kind: str = Field(default="regression", pattern="^(regression|requirement)$")
    changed_files: list[str] = Field(default_factory=list)
    verify_defect_ids: list[str] = Field(default_factory=list)
    include_related_regression: bool = True
    build_id: str = ""
    environment: str = "default"
    triggered_by: str = "ci-webhook"


@router.post("/webhooks/trigger")
def webhook_trigger_run(
    body: WebhookTriggerReq,
    bg: BackgroundTasks,
    x_aqa_webhook_token: str | None = Header(default=None),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """供 GitLab / Jenkins 提测流水线调用，自动触发当前版本的回归测试。"""
    expected = os.environ.get("AQA_WEBHOOK_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="服务端尚未配置 AQA_WEBHOOK_TOKEN，无法启用 Webhook 触发")
    if not x_aqa_webhook_token or not hmac.compare_digest(x_aqa_webhook_token, expected):
        raise HTTPException(status_code=401, detail="Webhook 密钥校验失败")
    if not db.get(ProjectRow, body.project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    if body.version_id:
        ver = assert_writable_version(db, body.project_id, body.version_id)
    else:
        ver = db.scalar(
            select(VersionRow)
            .where(
                VersionRow.project_id == body.project_id,
                VersionRow.status == "active",
                VersionRow.is_baseline.is_(False),
            )
            .order_by(VersionRow.created_at.desc())
        )
    if not ver or ver.project_id != body.project_id:
        raise HTTPException(status_code=404, detail="未找到可用的子版本")

    ver_results: list[dict[str, Any]] = []
    if body.verify_defect_ids:
        fix_build = (body.build_id or "").strip()
        if not fix_build:
            raise HTTPException(status_code=400, detail="触发缺陷修复复测（verify_defect_ids）时必须提供 build_id")
        env_name = (body.environment or "default").strip() or "default"
        dispatched_ver_tasks: list[str] = []
        for did in dict.fromkeys(str(x).strip() for x in body.verify_defect_ids if str(x).strip()):
            d_row = db.get(DefectRow, did)
            if not d_row or d_row.project_id != body.project_id or d_row.status == "rejected_fp":
                ver_results.append({"defect_id": did, "status": "skipped", "reason": "缺陷不存在或已驳回"})
                continue
            v_row, v_run, v_task, v_details = start_defect_verification(
                db,
                d_row,
                fix_build_id=fix_build,
                environment=env_name,
                include_related_regression=body.include_related_regression,
                triggered_by=body.triggered_by,
            )
            if v_task is not None:
                dispatched_ver_tasks.append(v_task.id)
            ver_results.append(
                {
                    "defect_id": d_row.id,
                    "defect_code": d_row.code,
                    "status": v_row.status,
                    "verification": defect_verification_to_view(v_row),
                    "run_id": v_run.id if v_run else None,
                    "task_id": v_task.id if v_task else None,
                    **v_details,
                }
            )
        submit(db, bg, dispatch_task, *(db.get(AgentTaskRow, tid) for tid in dispatched_ver_tasks))
        if not body.changed_files:
            return {
                "version_id": ver.id,
                "build_id": fix_build,
                "environment": env_name,
                "verifications": ver_results,
                "status": "ok",
            }

    stmt = select(TestCaseRow).where(TestCaseRow.project_id == body.project_id, TestCaseRow.version_id == ver.id)
    stmt = stmt.where(TestCaseRow.in_regression.is_(True)) if body.kind == "regression" else stmt.where(TestCaseRow.status == "approved")
    candidates = db.scalars(stmt).all()
    if body.changed_files:
        tokens = {seg.lower() for f in body.changed_files for seg in re.split(r"[:/\\._-]+", f) if len(seg) >= 3}
        trace_picked: list[str] = []
        fallback_picked: list[str] = []
        for c in candidates:
            hits = match_case_trace(c.trace, body.changed_files)
            if hits["code_refs"] or hits["api_endpoints"] or hits["db_tables"]:
                trace_picked.append(c.id)
            elif c.priority == "P0" or any(t in f"{c.module} {c.title} {' '.join(c.surfaces or [])}".lower() for t in tokens):
                fallback_picked.append(c.id)
        picked = trace_picked + [cid for cid in fallback_picked if cid not in set(trace_picked)]
        case_ids = picked or [c.id for c in candidates]
    else:
        case_ids = [c.id for c in candidates]
    if not case_ids:
        raise HTTPException(status_code=400, detail="当前版本暂无可执行的回归用例")

    cand_map = {c.id: c for c in candidates}
    selected_cases = [cand_map[cid] for cid in case_ids if cid in cand_map]
    preferred_kind = "regression_api" if body.kind == "regression" else None
    sel = select_executable_scripts(db, selected_cases, preferred_kind=preferred_kind)
    missing_dicts = [i.to_dict() for i in sel.missing]
    stale_dicts = [i.to_dict() for i in sel.stale]
    if not sel.runnable:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "所选 CI 回归用例均无匹配当前版本与预期哈希的可执行脚本",
                "missing_scripts": missing_dicts,
                "stale_scripts": stale_dicts,
            },
        )
    build_id = (body.build_id or "").strip()[:128]
    environment = (body.environment or "default").strip()[:64] or "default"
    manifest, m_items = create_run_manifest(
        db,
        project_id=body.project_id,
        version_id=ver.id,
        cases=selected_cases,
        selection=sel,
        scope_type="regression" if body.kind == "regression" else "version",
        scope_level="partial" if body.changed_files else "full",
        build_id=build_id,
        environment=environment,
        created_by=body.triggered_by,
        preferred_kind=preferred_kind,
    )
    blocked_ids = {i.case_id for i in [*sel.missing, *sel.stale]}
    for mit in m_items:
        if mit.test_case_id in blocked_ids:
            mit.execution_status = "blocked"
    refresh_manifest_summary(db, manifest, items=m_items)
    runnable_ids = [c.id for c in selected_cases if c.id in sel.runnable]

    run = TestRunRow(
        project_id=body.project_id, version_id=ver.id, manifest_id=manifest.id,
        build_id=build_id, environment=environment, kind=body.kind,
        scope={
            "case_ids": runnable_ids,
            "planned_case_ids": case_ids,
            "changed_files": body.changed_files,
            "manifest_id": manifest.id,
            "missing_scripts": missing_dicts,
            "stale_scripts": stale_dicts,
            "source": "webhook",
        },
        status="running", model="", triggered_by=body.triggered_by,
    )
    db.add(run)
    db.flush()
    task = AgentTaskRow(
        project_id=body.project_id, version_id=ver.id, workflow="test_execution", status="running", model="",
        payload={
            "run_id": run.id,
            "case_ids": runnable_ids,
            "kind": body.kind,
            "auto_diagnose": True,
            "manifest_id": manifest.id,
        },
        created_by=body.triggered_by,
    )
    db.add(task)
    submit(db, bg, dispatch_task, task)
    return {
        "run_id": run.id,
        "task_id": task.id,
        "manifest_id": manifest.id,
        "scope_id": manifest.id,
        "version_id": ver.id,
        "case_count": len(runnable_ids),
        "planned_count": len(selected_cases),
        **({"verifications": ver_results} if ver_results else {}),
        "skipped_count": len(blocked_ids),
        "missing_scripts": missing_dicts,
        "stale_scripts": stale_dicts,
        "status": "running",
    }


@router.get("/runtime/status")
def get_runtime_status(_: UserRow = Depends(get_current_user)) -> dict[str, Any]:
    """查询当前沙箱调度驱动状态（local / docker / kubernetes 每任务独立一次性容器）。"""
    return get_sandbox_driver().health()


class TaskCleanupReq(BaseModel):
    project_id: str
    version_id: str | None = None
    scope: str | None = None


def _task_matches_scope(t: AgentTaskRow, scope: str | None) -> bool:
    if not scope:
        return True
    wf = normalize_workflow(t.workflow)
    payload = t.payload or {}
    if scope == "rules":
        return wf == "rule_extraction"
    if scope == "autopilot":
        return wf == "full_auto"
    if scope == "test_cases":
        if wf in ("case_design", "case_import", "case_review"):
            return True
        if wf == "script_generation":
            return payload.get("kind") != "regression_api"
        if wf == "test_execution":
            return payload.get("kind") != "regression"
        return False
    if scope == "regression":
        if wf == "script_generation":
            return payload.get("kind") == "regression_api"
        if wf == "test_execution":
            return payload.get("kind") == "regression"
        return False
    if scope == "exploration":
        return wf == "exploration"
    return True


def _serialize_task(t: AgentTaskRow, history: list | None = None) -> dict[str, Any]:
    events = history or t.events or []
    return {
        "id": t.id,
        "project_id": t.project_id,
        "version_id": t.version_id,
        "workflow": normalize_workflow(t.workflow),
        "status": t.status,
        "model": t.model,
        "execution_mode": t.execution_mode,
        "container_ref": t.container_ref,
        "payload": t.payload or {},
        "result": t.result or {},
        "error": t.error,
        "events": events,
        "event_count": len(events),
        "created_by": t.created_by,
        "started_at": t.started_at.isoformat(),
        "finished_at": t.finished_at.isoformat() if t.finished_at else None,
    }


@router.get("/tasks")
def list_tasks(
    project_id: str | None = None,
    version_id: str | None = None,
    workflow: str | None = None,
    scope: str | None = None,
    limit: int = 50,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    capped_limit = max(1, min(limit, 200))
    candidate_limit = min(200, capped_limit * 3) if scope else capped_limit
    stmt = select(AgentTaskRow).order_by(AgentTaskRow.started_at.desc()).limit(candidate_limit)
    if project_id:
        assert_project_access(db, user, project_id)
        stmt = stmt.where(AgentTaskRow.project_id == project_id)
    elif user.role != "admin":
        stmt = stmt.where(AgentTaskRow.project_id.in_(
            select(ProjectMemberRow.project_id).where(ProjectMemberRow.user_id == user.id)
        ))
    if version_id and scope not in ("rules", "autopilot") and not is_baseline_version(db, version_id):
        stmt = stmt.where(AgentTaskRow.version_id == version_id)
    if scope == "autopilot" and not workflow:
        stmt = stmt.where(AgentTaskRow.workflow == "full_auto")
    if workflow:
        wfs = list(dict.fromkeys(normalize_workflow(w) for w in workflow.split(",") if normalize_workflow(w)))
        if len(wfs) == 1:
            stmt = stmt.where(AgentTaskRow.workflow == wfs[0])
        elif wfs:
            stmt = stmt.where(AgentTaskRow.workflow.in_(wfs))
    rows = db.scalars(stmt).all()
    matched = [t for t in rows if _task_matches_scope(t, scope)][:capped_limit]
    from aqa.coordination.events import durable, recent_batch
    histories = recent_batch(db, [t.id for t in matched]) if durable() else {}
    return [_serialize_task(t, histories.get(t.id)) for t in matched]


@router.get("/tasks/{task_id}")
def get_task(task_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict[str, Any]:
    t = db.get(AgentTaskRow, task_id)
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    assert_project_access(db, user, t.project_id)
    from aqa.coordination.events import durable, recent
    return _serialize_task(t, recent(db, t.id) if durable() else None)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, request: Request) -> dict:
    """强制终止运行中的任务，并立即销毁其独立 Docker 容器或 K8s Job + 临时 Secret。"""
    with session_scope() as db:
        user = resolve_user_from_request(request, db)
        if user.role not in ("admin", "qa"):
            raise HTTPException(status_code=403, detail="只读成员无写权限")
        t = db.get(AgentTaskRow, task_id)
        if not t:
            raise HTTPException(status_code=404, detail="任务不存在")
        assert_project_access(db, user, t.project_id)
        container_ref = t.container_ref
    ok = await cancel_dispatched_task(task_id)
    return {"cancelled": ok, "task_id": task_id, "container_ref": container_ref}


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict[str, str]:
    """删除单条已结束的 AI 任务记录。"""
    t = db.get(AgentTaskRow, task_id)
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    assert_project_access(db, user, t.project_id)
    if t.status in ("running", "queued"):
        raise HTTPException(status_code=409, detail="任务正在运行中，请先强制终止后再删除记录")
    db.delete(t)
    db.commit()
    return {"deleted": task_id}


@router.post("/tasks/cleanup")
def cleanup_tasks(
    body: TaskCleanupReq, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)
) -> dict[str, int]:
    """按项目/版本/页面作用域批量清理已结束的 AI 任务记录。"""
    assert_project_access(db, user, body.project_id)
    stmt = select(AgentTaskRow).where(
        AgentTaskRow.project_id == body.project_id,
        AgentTaskRow.status.in_(["completed", "failed", "cancelled"]),
    )
    if body.version_id and body.scope not in ("rules", "autopilot") and not is_baseline_version(db, body.version_id):
        stmt = stmt.where(AgentTaskRow.version_id == body.version_id)
    rows = db.scalars(stmt).all()
    deleted_count = 0
    for t in rows:
        if _task_matches_scope(t, body.scope):
            db.delete(t)
            deleted_count += 1
    db.commit()
    return {"deleted_count": deleted_count}


@router.get("/events/tasks/{task_id}")
async def stream_task_events(task_id: str, request: Request):
    """通过 SSE（`sse-starlette`）实时推送任务进度事件。

    在短事务内完成鉴权与历史事件快照后立即归还数据库连接，避免长连接 SSE 耗尽 MySQL 连接池。
    """
    with session_scope() as db:
        user = resolve_user_from_request(request, db)
        t = db.get(AgentTaskRow, task_id)
        if not t:
            raise HTTPException(status_code=404, detail="任务不存在")
        assert_project_access(db, user, t.project_id)
        from aqa.coordination.events import durable, stream
        if durable():
            return EventSourceResponse(stream(request, task_id), ping=20, headers={"Cache-Control":"no-cache"})
        initial_events = list(t.events or [])
        initial_status = t.status

    async def gen():
        for ev in initial_events:
            yield {"data": json.dumps(ev, ensure_ascii=False)}
        if initial_status in ("completed", "failed", "cancelled"):
            yield {"data": json.dumps({"type": "done", "status": initial_status}, ensure_ascii=False)}
            return
        q = event_bus.subscribe(f"task:{task_id}")
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                except TimeoutError:
                    continue
                yield {"data": json.dumps(ev, ensure_ascii=False)}
                if ev.get("type") == "done":
                    break
        finally:
            event_bus.unsubscribe(f"task:{task_id}", q)

    return EventSourceResponse(gen(), ping=20, headers={"Cache-Control": "no-cache"})
