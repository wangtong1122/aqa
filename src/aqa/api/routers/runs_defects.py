"""执行中心（单/多需求执行、版本回归执行、实时流、详情）与缺陷中心（按版本、级别/类型/状态、绑定用例）。"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, scope_contains, version_scope
from aqa.db.session import get_session
from aqa.db.tables import (
    AgentTaskRow,
    DefectPatternRow,
    DefectRow,
    RequirementRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import next_seq_code as _next_code
from aqa.export_xlsx import build_defects_xlsx, defect_to_export_row, export_options
from aqa.sandbox_driver import dispatch_task

router = APIRouter(prefix="/projects/{project_id}/versions/{version_id}", tags=["Runs & Defects"])

DEFECT_TYPES = [
    "参数校验未生效",
    "接口直抛500",
    "越权放行",
    "数据不一致",
    "状态流转异常",
    "页面布局调整",
    "操作交互优化",
    "性能超时",
    "其他",
]


class RunTriggerReq(BaseModel):
    kind: str = Field(default="requirement", pattern="^(requirement|regression)$")
    requirement_ids: list[str] = Field(default_factory=list)
    case_ids: list[str] = Field(default_factory=list)
    auto_diagnose: bool = True
    model: str | None = None


class DefectCreateIn(BaseModel):
    requirement_id: str | None = None
    test_case_id: str | None = None
    title: str = Field(min_length=2, max_length=300)
    severity: str = Field(default="major", pattern="^(critical|major|minor|trivial)$")
    defect_type: str = "其他"
    steps: list[str] = Field(default_factory=list)
    expected: str = ""
    actual: str = ""
    root_cause: str = ""


class DefectStatusReq(BaseModel):
    status: str = Field(pattern="^(pending_confirm|open|closed|rejected_fp)$")
    severity: str | None = Field(default=None, pattern="^(critical|major|minor|trivial)$")
    defect_type: str | None = None
    root_cause: str | None = None
    review_note: str = ""
    record_pattern: bool = False


class DefectExportReq(BaseModel):
    defect_ids: list[str] = Field(default_factory=list)
    severity: str | None = None
    defect_type: str | None = None
    status: str | None = None
    keyword: str = ""
    columns: list[str] = Field(default_factory=list)
    filename: str = ""


def _safe_xlsx_filename(raw: str, fallback: str) -> str:
    name = (raw or "").strip() or fallback
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" ._") or fallback
    if not name.lower().endswith(".xlsx"):
        name += ".xlsx"
    return name


def _run_view(r: TestRunRow) -> dict[str, Any]:
    return {
        "id": r.id, "project_id": r.project_id, "version_id": r.version_id, "kind": r.kind,
        "scope": r.scope or {}, "status": r.status, "model": r.model, "summary": r.summary or {},
        "triggered_by": r.triggered_by, "started_at": r.started_at.isoformat(),
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


def _defect_view(db: Session, d: DefectRow) -> dict[str, Any]:
    tc = db.get(TestCaseRow, d.test_case_id) if d.test_case_id else None
    return {
        "id": d.id, "code": d.code, "project_id": d.project_id, "version_id": d.version_id,
        "requirement_id": d.requirement_id, "test_case_id": d.test_case_id,
        "test_case_code": tc.code if tc else "", "test_case_title": tc.title if tc else "",
        "source_run_id": d.source_run_id, "title": d.title, "severity": d.severity,
        "defect_type": d.defect_type, "status": d.status, "steps": d.steps or [],
        "expected": d.expected, "actual": d.actual, "root_cause": d.root_cause,
        "evidence": d.evidence or [], "repro_count": d.repro_count, "repro_total": d.repro_total,
        "source_kind": d.source_kind, "confirmed_by": d.confirmed_by, "closed_by": d.closed_by,
        "review_note": d.review_note, "created_at": d.created_at.isoformat(),
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }


@router.get("/runs")
def list_runs(project_id: str, version_id: str, kind: str | None = None,
              user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = select(TestRunRow).where(TestRunRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(TestRunRow.version_id.in_(scope))
    if kind:
        stmt = stmt.where(TestRunRow.kind == kind)
    return [_run_view(r) for r in db.scalars(stmt.order_by(TestRunRow.started_at.desc()).limit(100)).all()]


@router.post("/runs")
def trigger_run(
    project_id: str, version_id: str, body: RunTriggerReq, bg: BackgroundTasks,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """触发单需求/多需求可执行用例运行，或版本全量 P0/P1 回归用例运行。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    if body.case_ids:
        case_ids = list(body.case_ids)
    elif body.kind == "regression":
        case_ids = list(
            db.scalars(
                select(TestCaseRow.id).where(
                    TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id, TestCaseRow.in_regression.is_(True)
                )
            ).all()
        )
    elif body.requirement_ids:
        case_ids = list(
            db.scalars(
                select(TestCaseRow.id).where(
                    TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id,
                    TestCaseRow.requirement_id.in_(body.requirement_ids), TestCaseRow.status == "approved",
                )
            ).all()
        )
    else:
        case_ids = list(
            db.scalars(
                select(TestCaseRow.id).where(
                    TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id, TestCaseRow.status == "approved"
                )
            ).all()
        )

    if not case_ids:
        raise HTTPException(status_code=400, detail="没有符合条件的已锁定测试用例可执行")

    run = TestRunRow(
        project_id=project_id, version_id=version_id, kind=body.kind,
        scope={"requirement_ids": body.requirement_ids, "case_ids": case_ids},
        status="running", model=body.model or "", triggered_by=user.username,
    )
    db.add(run)
    db.flush()
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="test_execution", status="running",
        model=body.model or "",
        payload={"run_id": run.id, "case_ids": case_ids, "kind": body.kind, "auto_diagnose": body.auto_diagnose},
        created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {"run_id": run.id, "task_id": task.id, "case_count": len(case_ids), "status": "running"}


@router.get("/runs/{run_id}")
def get_run_detail(project_id: str, version_id: str, run_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    r = db.get(TestRunRow, run_id)
    if not r or r.project_id != project_id or not scope_contains(scope, r.version_id):
        raise HTTPException(status_code=404, detail="执行记录不存在")
    results = db.scalars(select(TestResultRow).where(TestResultRow.run_id == run_id).order_by(TestResultRow.created_at)).all()
    return {
        **_run_view(r),
        "results": [
            {
                "id": x.id, "test_case_id": x.test_case_id, "test_case_code": x.test_case_code,
                "script_version": x.script_version, "outcome": x.outcome, "duration_s": x.duration_s,
                "expectation_results": x.expectation_results or [], "cleanup_results": x.cleanup_results or [],
                "evidence": x.evidence or [], "error_message": x.error_message,
                "diagnosis_category": x.diagnosis_category, "diagnosis_reasoning": x.diagnosis_reasoning,
                "healed_script_version": x.healed_script_version,
            }
            for x in results
        ],
    }


# ---- 缺陷中心（按版本）
@router.get("/defects/export-options")
def get_defect_export_options(
    project_id: str, version_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    version_scope(db, project_id, version_id)
    return export_options("defects")


@router.post("/defects/export")
def export_defects_xlsx(
    project_id: str, version_id: str, body: DefectExportReq,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> Response:
    """按选中项/筛选条件导出缺陷 xlsx（默认使用标准 BUG 列表模板列）。"""
    assert_project_access(db, user, project_id)
    ver, scope = version_scope(db, project_id, version_id)
    stmt = select(DefectRow).where(DefectRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(DefectRow.version_id.in_(scope))
    ids = [x for x in dict.fromkeys(str(i).strip() for i in body.defect_ids) if x]
    if ids:
        stmt = stmt.where(DefectRow.id.in_(ids))
    if body.severity:
        stmt = stmt.where(DefectRow.severity == body.severity)
    if body.defect_type:
        stmt = stmt.where(DefectRow.defect_type == body.defect_type)
    if body.status:
        stmt = stmt.where(DefectRow.status == body.status)
    rows = db.scalars(stmt.order_by(DefectRow.created_at.desc())).all()

    case_ids = {d.test_case_id for d in rows if d.test_case_id}
    req_ids = {d.requirement_id for d in rows if d.requirement_id}
    tc_map = {
        c.id: c
        for c in db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()
    } if case_ids else {}
    req_map = {
        r.id: r
        for r in db.scalars(select(RequirementRow).where(RequirementRow.id.in_(req_ids))).all()
    } if req_ids else {}
    ver_map = {
        v.id: v.name
        for v in db.scalars(select(VersionRow).where(VersionRow.project_id == project_id)).all()
    }
    kw = (body.keyword or "").strip().lower()
    export_rows: list[dict[str, Any]] = []
    for d in rows:
        tc = tc_map.get(d.test_case_id) if d.test_case_id else None
        if kw:
            hay = " ".join(
                [
                    str(d.code or ""),
                    str(d.title or ""),
                    str(d.root_cause or ""),
                    str(d.defect_type or ""),
                    str(getattr(tc, "code", "") or ""),
                    str(getattr(tc, "title", "") or ""),
                ]
            ).lower()
            if kw not in hay:
                continue
        export_rows.append(
            defect_to_export_row(
                d,
                version_name=ver_map.get(d.version_id, ver.name),
                test_case=tc,
                requirement=req_map.get(d.requirement_id) if d.requirement_id else None,
            )
        )
    filename = _safe_xlsx_filename(body.filename, f"{ver.name}-BUG列表")
    data = build_defects_xlsx(export_rows, body.columns or None)
    headers = {
        "Content-Disposition": f"attachment; filename=\"defects.xlsx\"; filename*=UTF-8''{quote(filename)}",
        "X-Export-Count": str(len(export_rows)),
    }
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@router.get("/defects")
def list_defects(
    project_id: str, version_id: str, severity: str | None = None, defect_type: str | None = None,
    status: str | None = None, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = select(DefectRow).where(DefectRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(DefectRow.version_id.in_(scope))
    if severity:
        stmt = stmt.where(DefectRow.severity == severity)
    if defect_type:
        stmt = stmt.where(DefectRow.defect_type == defect_type)
    if status:
        stmt = stmt.where(DefectRow.status == status)
    rows = db.scalars(stmt.order_by(DefectRow.created_at.desc())).all()
    return {"items": [_defect_view(db, d) for d in rows], "defect_types": DEFECT_TYPES}


@router.post("/defects")
def create_defect(project_id: str, version_id: str, body: DefectCreateIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    d = DefectRow(
        code=_next_code(db, DefectRow, project_id, "DEF"), project_id=project_id, version_id=version_id,
        status="open", source_kind="manual", confirmed_by=user.username,
        created_by={"workflow": "manual", "user": user.username}, **body.model_dump(),
    )
    db.add(d)
    db.commit()
    return _defect_view(db, d)


@router.patch("/defects/{defect_id}")
def update_defect(
    project_id: str, version_id: str, defect_id: str, body: DefectStatusReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    d.status = body.status
    if body.severity:
        d.severity = body.severity
    if body.defect_type:
        d.defect_type = body.defect_type
    if body.root_cause is not None:
        d.root_cause = body.root_cause
    if body.review_note:
        d.review_note = body.review_note
    if body.status == "open" and not d.confirmed_by:
        d.confirmed_by = user.username
    elif body.status == "closed":
        d.closed_by = user.username

    if body.record_pattern and d.status in ("open", "closed"):
        existing = db.scalar(
            select(DefectPatternRow).where(DefectPatternRow.project_id == project_id, DefectPatternRow.defect_type == d.defect_type)
        )
        if existing:
            ids = list(existing.linked_defect_ids or [])
            if d.id not in ids:
                ids.append(d.id)
                existing.linked_defect_ids = ids
                existing.occurrence_count = len(ids)
        else:
            db.add(
                DefectPatternRow(
                    project_id=project_id, title=f"{d.defect_type}：{d.title[:80]}", defect_type=d.defect_type,
                    severity=d.severity, symptom=d.actual[:300], root_cause_pattern=d.root_cause[:500],
                    prevention_rule=f"针对 {d.defect_type} 补充用例评审检查项与 P0/P1 接口回归用例。",
                    occurrence_count=1, linked_defect_ids=[d.id],
                )
            )
    db.commit()
    return _defect_view(db, d)
