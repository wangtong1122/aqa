"""质量驾驶舱（按版本）、质量进化中心、版本测试报告与模板、模型路由配置、后台任务与实时 SSE 流。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.config import RuntimeSettings, aqa_home, config_dir, load_models
from aqa.db.session import get_session
from aqa.db.tables import (
    AgentTaskRow,
    DefectPatternRow,
    ReleaseDecisionRow,
    ReportTemplateRow,
    TestReportRow,
    UserRow,
    VersionRow,
)
from aqa.reports import collect_version_stats, render_version_report
from aqa.workflows_db import event_bus

router = APIRouter(tags=["Cockpit, Evolution, Reports & Models"])


# ---------------------------------------------------------------- 质量驾驶舱（按版本）


@router.get("/projects/{project_id}/cockpit")
def get_cockpit(
    project_id: str, version_id: str | None = None,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict[str, Any]:
    proj = assert_project_access(db, user, project_id)
    versions = db.scalars(select(VersionRow).where(VersionRow.project_id == project_id).order_by(VersionRow.created_at.desc())).all()
    if not versions:
        return {"project": {"id": proj.id, "name": proj.name}, "version": None, "versions": []}
    target_v = next((v for v in versions if v.id == version_id), versions[0])
    ctx = collect_version_stats(db, project_id, target_v.id)
    cases = ctx["cases"]
    latest = ctx["latest_result_by_case"]

    # 5 维质量雷达图（按维度统计已审核通过用例的执行通过率与覆盖数）
    dim_labels = {"functional": "功能测试", "ux": "交互体验", "unit": "规则/单元", "security": "安全与权限", "integration": "多端集成"}
    radar = []
    for dim, label in dim_labels.items():
        sub = [c for c in cases if c.dimension == dim]
        approved = [c for c in sub if c.status == "approved"]
        passed = [c for c in approved if c.id in latest and latest[c.id].outcome == "passed"]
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

    # 跨版本趋势（最多最近 8 个版本）
    version_trend = []
    for v in reversed(versions[:8]):
        vs = collect_version_stats(db, project_id, v.id)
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
    summary: str = ""


@router.get("/projects/{project_id}/evolution")
def get_evolution(project_id: str, version_id: str | None = None,
                  user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    patterns = db.scalars(
        select(DefectPatternRow).where(DefectPatternRow.project_id == project_id).order_by(DefectPatternRow.occurrence_count.desc())
    ).all()
    versions = db.scalars(select(VersionRow).where(VersionRow.project_id == project_id).order_by(VersionRow.created_at.desc())).all()
    target_v = next((v for v in versions if v.id == version_id), versions[0] if versions else None)
    decisions = db.scalars(
        select(ReleaseDecisionRow).where(ReleaseDecisionRow.project_id == project_id).order_by(ReleaseDecisionRow.created_at.desc()).limit(20)
    ).all()
    v_name = {v.id: v.name for v in versions}
    current_gate = collect_version_stats(db, project_id, target_v.id)["gate"] if target_v else None
    trend = []
    for v in reversed(versions[:8]):
        vs = collect_version_stats(db, project_id, v.id)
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


@router.post("/projects/{project_id}/evolution/release-check")
def record_release_decision(project_id: str, body: ReleaseDecisionIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    v = db.get(VersionRow, body.version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    gate = collect_version_stats(db, project_id, v.id)["gate"]
    row = ReleaseDecisionRow(
        project_id=project_id, version_id=v.id, decision=gate["decision"], quality_score=gate["quality_score"],
        checklist=gate["checklist"], blocking_defect_ids=gate["blocking_defect_ids"],
        summary=body.summary or gate["summary"], created_by=user.username,
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "decision": row.decision, "quality_score": row.quality_score, "summary": row.summary}


# ---------------------------------------------------------------- 测试报告模板与版本报告


class ReportTemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    template_md: str = Field(min_length=10)
    is_default: bool = False


class GenerateReportReq(BaseModel):
    template_id: str | None = None
    title: str = ""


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
    rows = db.scalars(
        select(TestReportRow)
        .where(TestReportRow.project_id == project_id, TestReportRow.version_id == version_id)
        .order_by(TestReportRow.created_at.desc())
    ).all()
    return [
        {"id": r.id, "title": r.title, "template_id": r.template_id, "stats": r.stats or {},
         "content_md": r.content_md, "created_by": r.created_by, "created_at": r.created_at.isoformat()}
        for r in rows
    ]


@router.post("/projects/{project_id}/versions/{version_id}/reports/generate")
def generate_report(project_id: str, version_id: str, body: GenerateReportReq, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    proj = assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    tpl = db.get(ReportTemplateRow, body.template_id) if body.template_id else db.scalar(
        select(ReportTemplateRow)
        .where((ReportTemplateRow.project_id == project_id) | (ReportTemplateRow.project_id.is_(None)))
        .order_by(ReportTemplateRow.project_id.desc(), ReportTemplateRow.is_default.desc())
    )
    md_text, html_text, stats = render_version_report(db, proj, ver, tpl.template_md if tpl else None)
    rep = TestReportRow(
        project_id=project_id, version_id=version_id, template_id=tpl.id if tpl else None,
        title=body.title or f"{proj.name} · {ver.name} 版本测试报告",
        content_md=md_text, content_html=html_text, stats=stats, created_by=user.username,
    )
    db.add(rep)
    db.commit()
    return {"id": rep.id, "title": rep.title, "content_md": rep.content_md, "stats": rep.stats, "created_at": rep.created_at.isoformat()}


@router.get("/projects/{project_id}/versions/{version_id}/reports/{report_id}/export")
def export_report(
    project_id: str, version_id: str, report_id: str, format: str = "html",
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    rep = db.get(TestReportRow, report_id)
    if not rep or rep.project_id != project_id or rep.version_id != version_id:
        raise HTTPException(status_code=404, detail="报告不存在")
    if format == "md":
        return PlainTextResponse(rep.content_md, media_type="text/markdown; charset=utf-8")
    return Response(content=rep.content_html, media_type="text/html; charset=utf-8")


# ---------------------------------------------------------------- 模型路由配置 & 后台任务 SSE


class ModelsRoutePatch(BaseModel):
    routes: dict[str, str]
    models: dict[str, dict[str, Any]] | None = None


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
    return {
        "proxy_url": settings.proxy_url, "proxy_healthy": proxy_ok,
        "providers": {k: {"type": v.get("type")} for k, v in cfg.providers.items()},
        "models": cfg.models, "routes": cfg.routes, "usage": _aggregate_usage(),
    }


@router.put("/models")
def update_models_config(body: ModelsRoutePatch, _: UserRow = Depends(require_qa)) -> dict[str, Any]:
    target = config_dir() / "models.yaml"
    if not target.exists():
        example = config_dir() / "models.example.yaml"
        raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    else:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if body.models:
        raw["models"] = body.models
    raw["routes"] = body.routes
    target.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    load_models.cache_clear()
    return {"ok": True, "routes": raw["routes"]}


@router.get("/tasks")
def list_tasks(project_id: str | None = None, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    stmt = select(AgentTaskRow).order_by(AgentTaskRow.started_at.desc()).limit(50)
    if project_id:
        assert_project_access(db, user, project_id)
        stmt = stmt.where(AgentTaskRow.project_id == project_id)
    rows = db.scalars(stmt).all()
    return [
        {"id": t.id, "project_id": t.project_id, "version_id": t.version_id, "workflow": t.workflow,
         "status": t.status, "model": t.model, "result": t.result or {}, "error": t.error,
         "events": t.events or [], "created_by": t.created_by, "started_at": t.started_at.isoformat(),
         "finished_at": t.finished_at.isoformat() if t.finished_at else None}
        for t in rows
    ]


@router.get("/tasks/{task_id}")
def get_task(task_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    t = db.get(AgentTaskRow, task_id)
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    assert_project_access(db, user, t.project_id)
    return {
        "id": t.id, "project_id": t.project_id, "version_id": t.version_id, "workflow": t.workflow,
        "status": t.status, "model": t.model, "result": t.result or {}, "error": t.error,
        "events": t.events or [], "created_by": t.created_by, "started_at": t.started_at.isoformat(),
        "finished_at": t.finished_at.isoformat() if t.finished_at else None,
    }


@router.get("/events/tasks/{task_id}")
async def stream_task_events(task_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    t = db.get(AgentTaskRow, task_id)
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    assert_project_access(db, user, t.project_id)
    initial_events = list(t.events or [])
    initial_status = t.status

    async def gen():
        for ev in initial_events:
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        if initial_status in ("completed", "failed"):
            yield f"data: {json.dumps({'type': 'done', 'status': initial_status}, ensure_ascii=False)}\n\n"
            return
        q = event_bus.subscribe(f"task:{task_id}")
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev.get("type") == "done":
                        break
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            event_bus.unsubscribe(f"task:{task_id}", q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
