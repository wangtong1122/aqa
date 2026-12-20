"""执行中心（单/多需求执行、版本回归执行、实时流、详情）与缺陷中心（按版本、级别/类型/状态、绑定用例）。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import (
    assert_writable_version,
    scope_contains,
    validate_manifest,
    version_label,
    version_scope,
)
from aqa.coordination.dedup import ensure_execution_available
from aqa.coordination.queue import enqueue_many
from aqa.db.repositories.lists import (
    DEFECT_COLUMNS,
    DefectRelations,
    case_results,
    defect_relations,
    result_contexts,
    scoped_rows,
)
from aqa.db.session import get_session
from aqa.db.tables import (
    AgentTaskRow,
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectPatternRow,
    DefectRow,
    DefectVerificationRow,
    ExplorationSessionRow,
    ProjectRow,
    RequirementRow,
    RunManifestItemRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import next_seq_code as _next_code
from aqa.export_xlsx import build_defects_xlsx, defect_to_export_row, export_options
from aqa.models import RunRecord
from aqa.quality_gates import (
    create_run_manifest,
    refresh_manifest_summary,
    resolve_scope_requirements,
    select_executable_scripts,
)
from aqa.store import exploration_directory, run_directory
from aqa.workflows.defects import (
    defect_verification_to_view,
    split_defect,
    start_defect_verification,
    unmerge_defect,
)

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
    include_regression: bool = False
    build_id: str = ""
    environment: str = "default"
    manifest_id: str | None = None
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
    close_reason: str = ""
    record_pattern: bool = False


class DefectVerifyFixReq(BaseModel):
    fix_build_id: str = Field(min_length=1, max_length=128)
    environment: str = "default"
    include_related_regression: bool = True
    model: str | None = None


class DefectReproduceReq(BaseModel):
    build_id: str = ""
    environment: str = "default"
    auto_diagnose: bool = False
    model: str | None = None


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
        "manifest_id": r.manifest_id, "build_id": r.build_id or "", "environment": r.environment or "default",
        "source": (r.scope or {}).get("source"),
        "scope": r.scope or {}, "status": r.status, "model": r.model, "summary": r.summary or {},
        "artifacts_meta": r.artifacts_meta or {},
        "triggered_by": r.triggered_by, "started_at": r.started_at.isoformat(),
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


class DefectSplitReq(BaseModel):
    observation_ids: list[str] = Field(min_length=1)
    title: str | None = Field(default=None, max_length=300)


class DefectUnmergeReq(BaseModel):
    observation_ids: list[str] | None = None
    source_defect_id: str | None = None


def _defect_view(db: Session, d: DefectRow) -> dict[str, Any]:
    return _render_defect(d, defect_relations(db, [d]))


def _render_defect(d: DefectRow, refs: DefectRelations, *, summary: bool = False) -> dict[str, Any]:
    code, title = refs.cases.get(d.test_case_id, ("", ""))
    primary = [d.test_case_id] if d.test_case_id else []
    links = refs.links.get(d.id, [])
    view = {
        "id": d.id, "code": d.code, "project_id": d.project_id, "version_id": d.version_id,
        "test_case_id": d.test_case_id, "test_case_code": code, "test_case_title": title,
        "linked_cases": [
            {"test_case_id": cid, "code": refs.cases[cid][0], "title": refs.cases[cid][1]}
            for cid in dict.fromkeys(primary + links) if cid in refs.cases
        ],
        "title": d.title, "severity": d.severity, "defect_type": d.defect_type, "status": d.status,
        "root_cause": d.root_cause, "verification_status": d.verification_status or "",
        "source_kind": d.source_kind, "created_at": d.created_at.isoformat(),
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }
    if summary:
        return view
    rel_ids = [str(x) for x in (d.related_defect_ids or []) if str(x)]
    return {
        **view, "requirement_id": d.requirement_id,
        "linked_case_ids": list(dict.fromkeys(links + primary)), "observation_count": refs.counts.get(d.id, 0),
        "fingerprint": d.fingerprint or "", "build_id": d.build_id or "",
        "fix_build_id": d.fix_build_id or "", "verified_build_id": d.verified_build_id or "",
        "close_reason": d.close_reason or "", "reopen_count": int(d.reopen_count or 0),
        "related_defect_ids": rel_ids,
        "related_defects": [refs.related[rid] for rid in dict.fromkeys(rel_ids) if rid in refs.related],
        "source_run_id": d.source_run_id, "steps": d.steps or [],
        "expected": d.expected, "actual": d.actual,
        "evidence": d.evidence or [], "repro_count": d.repro_count, "repro_total": d.repro_total,
        "confirmed_by": d.confirmed_by, "closed_by": d.closed_by, "review_note": d.review_note,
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


def _run_scope(
    db: Session, project_id: str, version_id: str, body: RunTriggerReq, *, metadata_only: bool = False,
) -> tuple[list[TestCaseRow], list[str], str, str, dict[str, str]]:
    """预检和正式执行共用范围解析，勾选用例时保留未生效项以便提示。"""
    req_filter = list(dict.fromkeys(str(r).strip() for r in (body.requirement_ids or []) if str(r).strip()))
    if req_filter and not body.case_ids:
        _, invalid_reqs = resolve_scope_requirements(db, project_id, version_id, req_filter)
        if invalid_reqs:
            raise HTTPException(
                status_code=400,
                detail={"message": f"显式选择的需求不存在或不属于当前版本: {', '.join(invalid_reqs)}", "invalid_requirement_ids": invalid_reqs},
            )

    scope = select(TestCaseRow).where(
        TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id,
    ).order_by(TestCaseRow.priority, TestCaseRow.code)
    if metadata_only:
        scope = scope.options(load_only(
            TestCaseRow.id, TestCaseRow.code, TestCaseRow.title, TestCaseRow.status, TestCaseRow.version,
            TestCaseRow.expectations, TestCaseRow.locked_hash, TestCaseRow.kinds, TestCaseRow.dimension,
            TestCaseRow.regression_kind, raiseload=True,
        ))
    approved = scope.where(TestCaseRow.status == "approved")
    regression = approved.where(TestCaseRow.in_regression.is_(True))
    if body.case_ids:
        uniq_cids = list(dict.fromkeys(body.case_ids))
        cases = list(db.scalars(scope.where(TestCaseRow.id.in_(uniq_cids))))
        if len(cases) != len(uniq_cids):
            raise HTTPException(422, "所选用例不存在或不属于当前子版本")
        scope_type, scope_level = ("regression" if body.kind == "regression" else "custom"), "partial"
    elif body.kind == "regression":
        cases = list(db.scalars(regression))
        scope_type, scope_level = "regression", "full"
    elif req_filter:
        cases = list(db.scalars(approved.where(TestCaseRow.requirement_id.in_(req_filter))))
        scope_type, scope_level = "requirement", "partial"
    else:
        cases = list(db.scalars(approved))
        scope_type, scope_level = "version", "full"

    # 先保留用户指定的范围。额外补入的回归用例单独标记来源，重叠用例只登记一次。
    origin_map: dict[str, str] = {c.id: "scope" for c in cases}
    if body.include_regression and (req_filter or body.case_ids):
        for rc in db.scalars(regression):
            if rc.id not in origin_map:
                origin_map[rc.id] = "regression"
                cases.append(rc)

    return cases, req_filter, scope_type, scope_level, origin_map


@router.post("/runs/check")
def check_run(
    project_id: str, version_id: str, body: RunTriggerReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict[str, int]:
    """仅核对操作条件，既不创建运行记录也不入队。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    cases, *_ = _run_scope(db, project_id, version_id, body, metadata_only=True)
    approved = [tc for tc in cases if tc.status == "approved"]
    sel = select_executable_scripts(
        db, approved, preferred_kind="regression_api" if body.kind == "regression" else None, metadata_only=True,
    )
    return {
        "total": len(cases), "unapproved": len(cases) - len(approved),
        "missing": len(sel.missing), "stale": len(sel.stale),
        "ready": len(sel.ready), "unverified": len(sel.unverified),
    }


@router.post("/runs")
def trigger_run(
    project_id: str, version_id: str, body: RunTriggerReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """触发单需求/多需求可执行用例运行，或版本全量 P0/P1 回归用例运行。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    cases, req_filter, scope_type, scope_level, origin_map = _run_scope(db, project_id, version_id, body)
    if any(tc.status != "approved" for tc in cases):
        raise HTTPException(400, "所选用例中有未生效的用例，请先确认生效后再执行")
    if not cases:
        raise HTTPException(status_code=400, detail="没有符合条件的已锁定测试用例可执行")

    preferred_kind = "regression_api" if body.kind == "regression" else None
    sel = select_executable_scripts(db, cases, preferred_kind=preferred_kind)
    if body.kind == "requirement" and sel.unverified:
        raise HTTPException(400, "存在待验证脚本，请先重新生成并完成验证后再执行")
    missing_dicts = [i.to_dict() for i in sel.missing]
    stale_dicts = [i.to_dict() for i in sel.stale]
    if not sel.runnable:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "所选用例均无匹配当前版本与预期哈希的可执行脚本",
                "missing_scripts": missing_dicts,
                "stale_scripts": stale_dicts,
            },
        )

    build_id = (body.build_id or "").strip()[:128]
    environment = (body.environment or "default").strip()[:64] or "default"
    manifest = validate_manifest(
        db, project_id, version_id, body.manifest_id, body.build_id,
        body.environment if "environment" in body.model_fields_set else None,
    )
    blocked_ids = {i.case_id for i in [*sel.missing, *sel.stale]}
    # 清单保留全部必测项，防重只检查实际派发的用例。
    case_ids = [c.id for c in cases if c.id in sel.runnable]
    if manifest is not None:
        build_id, environment = manifest.build_id, manifest.environment
    ensure_execution_available(db, project_id, version_id, body.kind, case_ids, build_id, environment)
    if manifest is None:
        manifest, m_items = create_run_manifest(
            db,
            project_id=project_id,
            version_id=version_id,
            cases=cases,
            selection=sel,
            scope_type=scope_type,
            scope_level=scope_level,
            requirement_ids=req_filter,
            include_regression=body.include_regression,
            origin_by_case_id=origin_map,
            build_id=build_id,
            environment=environment,
            created_by=user.username,
            preferred_kind=preferred_kind,
        )
    else:
        m_items = list(db.scalars(select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == manifest.id)).all())
        # 参数化用例可能占多行。复用清单时按用例集合比较，逐参数对账留给执行阶段。
        if {c.id for c in cases} != {item.test_case_id for item in m_items}:
            raise HTTPException(409, "执行范围与原清单不一致，请新建清单")
    for mit in m_items:
        if mit.test_case_id in blocked_ids:
            mit.execution_status = "blocked"
    refresh_manifest_summary(db, manifest, items=m_items)

    run = TestRunRow(
        project_id=project_id, version_id=version_id, manifest_id=manifest.id,
        build_id=build_id, environment=environment, kind=body.kind,
        scope={
            "requirement_ids": req_filter,
            "case_ids": case_ids,
            "planned_case_ids": [c.id for c in cases],
            "require_verified": body.kind == "requirement",
            "include_regression": body.include_regression,
            "manifest_id": manifest.id,
            "missing_scripts": missing_dicts,
            "stale_scripts": stale_dicts,
        },
        status="running", model=body.model or "", triggered_by=user.username,
    )
    db.add(run)
    db.flush()
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="test_execution",
        model=body.model or "",
        payload={
            "run_id": run.id,
            "case_ids": case_ids,
            "kind": body.kind,
            "auto_diagnose": body.auto_diagnose,
            "manifest_id": manifest.id,
        },
        created_by=user.username,
    )
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {
        "run_id": run.id,
        "task_id": task.id,
        "manifest_id": manifest.id,
        "scope_id": manifest.id,
        "case_count": len(case_ids),
        "planned_count": len(cases),
        "skipped_count": len(blocked_ids),
        "missing_scripts": missing_dicts,
        "stale_scripts": stale_dicts,
        "status": task.status,
    }


def _result_view(x: TestResultRow, title: str | None, exec_run_id: str, context: dict) -> dict[str, Any]:
    # 只关联本条结果明确引用的证据。批次录像可能包含其他用例。
    paths: dict[tuple[str, str], None] = {}
    for ref in x.evidence or []:
        if not isinstance(ref, str):
            continue
        source, rel = _evidence_ref(ref)
        if not source and exec_run_id and ref.startswith(("evidence/", "videos/")):
            source, rel = _evidence_ref(f"run:{exec_run_id}/{ref}")
        # 诊断重跑的证据也可能写入同一字段，不能把它们当成本次执行的截图或录像。
        if not source.startswith("run:") or (exec_run_id and source != f"run:{exec_run_id}"):
            continue
        if Path(rel).suffix.lower() in {".png", ".jpg", ".jpeg", ".webm", ".jsonl", ".log", ".txt"}:
            paths[(source[4:], rel)] = None
    return {
        "id": x.id, "test_case_id": x.test_case_id, "test_case_code": x.test_case_code,
        **context,
        "test_case_title": title or "",
        "script_version": x.script_version, "test_case_version": x.test_case_version,
        "locked_hash": x.locked_hash or "", "script_hash": x.script_hash or "",
        "param_key": x.param_key or "default", "manifest_item_id": x.manifest_item_id,
        "is_valid_for_gate": bool(x.is_valid_for_gate),
        "outcome": x.outcome, "duration_s": x.duration_s,
        "expectation_results": x.expectation_results or [], "cleanup_results": x.cleanup_results or [],
        "evidence": x.evidence or [], "error_message": x.error_message,
        "artifacts": [{"source": source, "path": path} for source, path in paths],
        "diagnosis_category": x.diagnosis_category, "diagnosis_reasoning": x.diagnosis_reasoning,
        "healed_script_version": x.healed_script_version,
    }


@router.get("/test-cases/{case_id}/runs")
def case_run_history(
    project_id: str, version_id: str, case_id: str,
    page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=100),
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    case = db.execute(
        select(TestCaseRow.title, TestCaseRow.version_id)
        .where(TestCaseRow.id == case_id, TestCaseRow.project_id == project_id)
    ).first()
    if not case or not scope_contains(scope, case.version_id):
        raise HTTPException(status_code=404, detail="用例不存在")
    # 先按用例筛选，再分页，避免其他批次挤掉这条用例的历史。
    stmt = (
        case_results(project_id, scope)
        .where(TestResultRow.test_case_id == case_id)
        .add_columns(TestRunRow.started_at, TestRunRow.kind, TestRunRow.scope["exec_run_id"].as_string())
    )
    total = db.scalar(stmt.with_only_columns(func.count(TestResultRow.id)))
    rows = db.execute(
        stmt.order_by(TestRunRow.started_at.desc(), TestRunRow.id.desc(), TestResultRow.created_at.desc(), TestResultRow.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    contexts = result_contexts(db, project_id, [(r, kind) for r, _, kind, _ in rows])
    return {
        "total": total,
        "items": [
            {
                "started_at": started, "kind": kind,
                "result": _result_view(result, case.title, exec_id or "", contexts[result.id]),
            }
            for result, started, kind, exec_id in rows
        ],
    }


@router.get("/runs/{run_id}")
def get_run_detail(project_id: str, version_id: str, run_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    r = db.get(TestRunRow, run_id)
    if not r or r.project_id != project_id or not scope_contains(scope, r.version_id):
        raise HTTPException(status_code=404, detail="执行记录不存在")
    results = db.execute(
        select(TestResultRow, TestCaseRow.title)
        .outerjoin(TestCaseRow, (TestCaseRow.id == TestResultRow.test_case_id) & (TestCaseRow.project_id == project_id))
        .where(TestResultRow.run_id == run_id)
        .order_by(TestResultRow.created_at, TestResultRow.id)
    ).all()
    contexts = result_contexts(db, project_id, [(res, r.kind) for res, _ in results])
    exec_run_id = (r.scope or {}).get("exec_run_id", "")
    return {
        **_run_view(r),
        "results": [_result_view(result, title, exec_run_id, contexts[result.id]) for result, title in results],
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
    stmt = scoped_rows(DefectRow, project_id, scope)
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
        v.id: version_label(v)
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
                version_name=ver_map.get(d.version_id, version_label(ver)),
                test_case=tc,
                requirement=req_map.get(d.requirement_id) if d.requirement_id else None,
            )
        )
    filename = _safe_xlsx_filename(body.filename, f"{version_label(ver)}-BUG列表")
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
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0, summary: bool = False,
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = scoped_rows(DefectRow, project_id, scope)
    if summary:
        stmt = stmt.options(load_only(*DEFECT_COLUMNS, raiseload=True))
    if severity:
        stmt = stmt.where(DefectRow.severity == severity)
    if defect_type:
        stmt = stmt.where(DefectRow.defect_type == defect_type)
    if status:
        stmt = stmt.where(DefectRow.status == status)
    stmt = stmt.order_by(DefectRow.created_at.desc(), DefectRow.id.desc()).offset(offset).limit(limit)
    rows = db.scalars(stmt).all()
    refs = defect_relations(db, rows, summary=summary)
    return {"items": [_render_defect(d, refs, summary=summary) for d in rows], "defect_types": DEFECT_TYPES}


@router.get("/defects/{defect_id}")
def get_defect(
    project_id: str, version_id: str, defect_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.scalar(scoped_rows(DefectRow, project_id, scope).where(DefectRow.id == defect_id))
    if row is None:
        raise HTTPException(404, "缺陷不存在")
    return _defect_view(db, row)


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
    # 手动关闭和复测通过分别记录，避免把有理由的例外当成修复证据。
    if body.status == "closed" and (d.verification_status or "") != "verified":
        reason = (body.close_reason or body.review_note or "").strip()
        if not reason:
            raise HTTPException(
                status_code=400,
                detail="该缺陷尚未通过修复复测，手动例外关闭必须填写关闭原因（close_reason 或 review_note）",
            )
        d.close_reason = reason
        d.verification_status = "exception_closed"
    elif body.close_reason:
        d.close_reason = body.close_reason.strip()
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


@router.get("/defects/{defect_id}/observations")
def list_defect_observations(
    project_id: str,
    version_id: str,
    defect_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """查询缺陷下的独立观察/复现尝试记录及关联用例。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    obs = db.scalars(
        select(DefectObservationRow)
        .where(DefectObservationRow.defect_id == d.id)
        .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
    ).all()
    links = db.scalars(
        select(DefectCaseLinkRow).where(DefectCaseLinkRow.defect_id == d.id).order_by(DefectCaseLinkRow.created_at)
    ).all()
    tc_ids = list({o.test_case_id for o in obs if o.test_case_id} | {lk.test_case_id for lk in links})
    tc_map = {
        c.id: c for c in db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(tc_ids))).all()
    } if tc_ids else {}
    return {
        "defect_id": d.id,
        "defect_code": d.code,
        "items": [
            {
                "id": o.id,
                "defect_id": o.defect_id,
                "attempt_id": o.attempt_id,
                "test_case_id": o.test_case_id,
                "test_case_code": tc_map[o.test_case_id].code if o.test_case_id in tc_map else "",
                "run_id": o.run_id,
                "build_id": o.build_id or "",
                "surface": o.surface or "",
                "source_kind": o.source_kind,
                "outcome": o.outcome,
                "assertion_id": o.assertion_id or "",
                "diff_type": o.diff_type or "",
                "fingerprint": o.fingerprint or "",
                "is_independent_repro": bool(o.is_independent_repro),
                "is_verified": bool(o.is_verified),
                "matched_primary": bool(o.matched_primary),
                "title": o.title or "",
                "defect_type": o.defect_type or "",
                "actual": o.actual or "",
                "evidence": o.evidence or [],
                "merged_from_defect_id": o.merged_from_defect_id,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in obs
        ],
        "linked_cases": [
            {
                "test_case_id": lk.test_case_id,
                "code": tc_map[lk.test_case_id].code if lk.test_case_id in tc_map else "",
                "title": tc_map[lk.test_case_id].title if lk.test_case_id in tc_map else "",
                "relation": lk.relation,
            }
            for lk in links
        ],
    }


@router.post("/defects/{defect_id}/split")
def split_defect_endpoint(
    project_id: str,
    version_id: str,
    defect_id: str,
    body: DefectSplitReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """将指定观察记录拆分为一条独立缺陷。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    try:
        new_def = split_defect(db, d.id, body.observation_ids, title=body.title, user=user.username)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    db.refresh(d)
    db.refresh(new_def)
    refs = defect_relations(db, [d, new_def])
    return {"source_defect": _render_defect(d, refs), "new_defect": _render_defect(new_def, refs)}


@router.post("/defects/{defect_id}/unmerge")
def unmerge_defect_endpoint(
    project_id: str,
    version_id: str,
    defect_id: str,
    body: DefectUnmergeReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """撤销误合并，将被归并的观察记录还原为独立缺陷。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    try:
        restored = unmerge_defect(
            db,
            d.id,
            observation_ids=body.observation_ids,
            source_defect_id=body.source_defect_id,
            user=user.username,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    rows = [d, *restored]
    db.scalars(
        select(DefectRow).where(DefectRow.id.in_([row.id for row in rows]))
        .execution_options(populate_existing=True)
    ).all()
    refs = defect_relations(db, rows)
    return {
        "source_defect": _render_defect(d, refs),
        "restored_defects": [_render_defect(rd, refs) for rd in restored],
    }


@router.post("/defects/{defect_id}/verify-fix")
def verify_defect_fix(
    project_id: str,
    version_id: str,
    defect_id: str,
    body: DefectVerifyFixReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """发起针对单个缺陷的修复验证（复测）；主用例脚本缺失/过期时写入 blocked 记录且不关单。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    ver, run, task, details = start_defect_verification(
        db,
        d,
        fix_build_id=body.fix_build_id,
        environment=body.environment,
        include_related_regression=body.include_related_regression,
        triggered_by=user.username,
        model=body.model,
    )
    enqueue_many(db, task)
    db.commit()
    return {
        "verification": defect_verification_to_view(ver),
        "defect": _defect_view(db, d),
        "run_id": run.id if run else None,
        "task_id": task.id if task else None,
        "manifest_id": ver.manifest_id,
        "status": ver.status,
        **details,
    }


@router.get("/defects/{defect_id}/verifications")
def list_defect_verifications(
    project_id: str,
    version_id: str,
    defect_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """查询指定缺陷的修复验证历史记录。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    rows = db.scalars(
        select(DefectVerificationRow)
        .where(DefectVerificationRow.defect_id == d.id)
        .order_by(DefectVerificationRow.created_at.desc(), DefectVerificationRow.id.desc())
    ).all()
    return {
        "defect_id": d.id,
        "defect_code": d.code,
        "verification_status": d.verification_status or "",
        "items": [defect_verification_to_view(r) for r in rows],
    }


def _classify_artifact_kind(name: str) -> str:
    low = (name or "").lower()
    if low.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return "screenshot"
    if low.endswith((".webm", ".mp4")):
        return "video"
    if low.endswith(".zip") and "trace" in low:
        return "trace"
    if low.endswith((".html", ".htm")):
        return "dom"
    if low.endswith("http.jsonl"):
        return "http_log"
    if low.endswith("db.jsonl"):
        return "db_log"
    return "other"


def _evidence_ref(ref: str) -> tuple[str, str]:
    """解析带来源的证据引用。相对路径需要由对应的执行记录定位。"""
    ref = str(ref or "").strip()
    if "/runs/" in ref and not ref.startswith(("run:", "exploration:")):
        ref = "run:" + ref.split("/runs/", 1)[1]
    source, _, rel = ref.partition("/")
    if not re.fullmatch(r"(run|exploration):[\w.-]+", source) or source.endswith((":.", ":..")):
        return "", ""
    if ".." in Path(rel).parts or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return "", ""
    return source, rel


def _screenshot_hash(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        # 文件可能已被清理。缺少哈希时保留独立条目。
        return None


@router.get("/defects/{defect_id}/evidence-summary")
def get_defect_evidence_summary(
    project_id: str,
    version_id: str,
    defect_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """返回缺陷首屏证据摘要、带状态的产物清单（截图/视频/Trace/日志）与合并时间线。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")

    proj = db.get(ProjectRow, project_id)
    tc = db.get(TestCaseRow, d.test_case_id) if d.test_case_id else None
    obs = list(
        db.scalars(
            select(DefectObservationRow)
            .where(DefectObservationRow.defect_id == d.id)
            .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
        ).all()
    )

    run_ids: list[str] = []
    if d.source_run_id:
        run_ids.append(d.source_run_id)
    for o in obs:
        if o.run_id and o.run_id not in run_ids:
            run_ids.append(o.run_id)
    runs = list(db.scalars(select(TestRunRow).where(TestRunRow.id.in_(run_ids))).all()) if run_ids else []

    # 收集关联用例最新失败结果以抽取首个失败断言与最近通过断言
    results: list[TestResultRow] = []
    if run_ids and d.test_case_id:
        results = list(
            db.scalars(
                select(TestResultRow)
                .where(TestResultRow.run_id.in_(run_ids), TestResultRow.test_case_id == d.test_case_id)
                .order_by(TestResultRow.created_at.desc())
            ).all()
        )
    elif d.test_case_id:
        results = list(
            db.scalars(
                select(TestResultRow)
                .where(TestResultRow.test_case_id == d.test_case_id)
                .order_by(TestResultRow.created_at.desc())
                .limit(5)
            ).all()
        )

    first_failed_assertion: dict[str, Any] | None = None
    last_passed_assertion: dict[str, Any] | None = None
    for res in results:
        for er in res.expectation_results or []:
            if not isinstance(er, dict):
                continue
            eid = str(er.get("id") or er.get("expectation_id") or "").strip()
            ok = er.get("passed") if "passed" in er else (er.get("ok") if "ok" in er else str(er.get("status") or "").lower() == "passed")
            if ok is False and first_failed_assertion is None:
                first_failed_assertion = {
                    "id": eid or "UNKNOWN",
                    "description": str(er.get("description") or er.get("title") or ""),
                    "expected": str(er.get("expected") or d.expected or "")[:400],
                    "actual": str(er.get("actual") or er.get("message") or d.actual or "")[:600],
                }
            elif ok is True and first_failed_assertion is None:
                last_passed_assertion = {
                    "id": eid or "OK",
                    "description": str(er.get("description") or er.get("title") or ""),
                }
        if first_failed_assertion is not None:
            break

    if first_failed_assertion is None and (d.expected or d.actual or obs):
        aid = next((o.assertion_id for o in obs if o.assertion_id), "")
        first_failed_assertion = {
            "id": aid or "ASSERTION",
            "description": d.title,
            "expected": (d.expected or "")[:400],
            "actual": (d.actual or "")[:600],
        }

    # 一次平台批次可能对应多次 pytest 执行。复现优先按自己的 run: 引用归属。
    run_sources = {
        r.id: _evidence_ref(f"run:{r.scope.get('exec_run_id') or ''}")[0]
        for r in runs if isinstance(r.scope, dict)
    }
    runs_by_source = {run_sources[r.id]: r for r in runs if run_sources.get(r.id)}
    files_by_source: dict[str, set[str]] = {source: set() for source in runs_by_source}
    observations_by_source: dict[str, DefectObservationRow] = {}
    results_by_source: dict[str, TestResultRow] = {}

    def collect_refs(refs: list[str]) -> set[str]:
        sources = set()
        for ref in refs:
            source, rel = _evidence_ref(ref)
            if source:
                sources.add(source)
                files = files_by_source.setdefault(source, set())
                if rel:
                    files.add(rel)
        return sources

    collect_refs(d.evidence or [])
    for o in obs:
        sources = collect_refs(o.evidence or [])
        if not sources and o.run_id and run_sources.get(o.run_id):
            sources.add(run_sources[o.run_id])
        for source in sources:
            observations_by_source[source] = o
    for res in results:
        sources = collect_refs(res.evidence or [])
        if run_sources.get(res.run_id):
            sources.add(run_sources[res.run_id])
        for source in sources:
            results_by_source.setdefault(source, res)

    evidence_sources: list[dict[str, Any]] = []

    def add_source(source: str, kind: str, started_at: datetime | None, outcome: str = "") -> None:
        observation = observations_by_source.get(source)
        result = results_by_source.get(source)
        if observation:
            started_at = started_at or observation.created_at
            outcome = observation.outcome
        elif result:
            started_at = started_at or result.created_at
            outcome = result.outcome
        evidence_sources.append({
            "source": source,
            "kind": kind,
            "started_at": started_at.astimezone(UTC).isoformat(timespec="microseconds") if started_at else None,
            "outcome": outcome,
        })

    artifacts: list[dict[str, Any]] = []
    seen_art_keys: set[str] = set()
    video_statuses: set[str] = set()
    save_errors: list[str] = []
    http_log_paths: list[Path] = []

    def _add_artifact(item: dict[str, Any]) -> None:
        key = f"{item['source']}:{item['kind']}:{item.get('rel_path') or item['name']}:{item['status']}"
        if key in seen_art_keys:
            return
        seen_art_keys.add(key)
        artifacts.append(item)
        if item.get("kind") == "video":
            video_statuses.add(str(item.get("status") or ""))

    def _run_urls(erid: str, rel: str, kind: str) -> tuple[str, str]:
        f_url = f"/api/v1/projects/{quote(project_id)}/artifacts/run/{quote(erid)}/{quote(rel, safe='/')}"
        t_url = (
            f"/api/v1/projects/{quote(project_id)}/artifacts/trace-info/{quote(erid)}/{quote(rel, safe='/')}"
            if kind == "trace"
            else ""
        )
        return f_url, t_url

    def _exp_urls(sid: str, rel: str, kind: str) -> tuple[str, str]:
        f_url = f"/api/v1/projects/{quote(project_id)}/artifacts/exploration/{quote(sid)}/{quote(rel, safe='/')}"
        t_url = (
            f"/api/v1/projects/{quote(project_id)}/artifacts/exploration-trace-info/{quote(sid)}/{quote(rel, safe='/')}"
            if kind == "trace"
            else ""
        )
        return f_url, t_url

    def add_file(source: str, folder: Path, rel: str) -> None:
        fp = folder / rel
        if not _evidence_ref(f"{source}/{rel}")[0] or not fp.resolve().is_relative_to(folder):
            return
        kind = _classify_artifact_kind(rel)
        origin, source_id = source.split(":", 1)
        urls = _run_urls if origin == "run" else _exp_urls
        f_url, t_url = urls(source_id, rel, kind)
        exists = fp.is_file()
        if exists and kind == "http_log":
            http_log_paths.append(fp)
        _add_artifact({
            "kind": kind,
            "source": source,
            "name": fp.name,
            "rel_path": rel,
            "status": "available" if exists else "missing",
            "url": f_url if exists else "",
            "trace_info_url": t_url if exists else "",
            "size_bytes": fp.stat().st_size if exists else None,
            "sha256": _screenshot_hash(fp) if exists and kind == "screenshot" else None,
        })

    def add_recording_status(source: str, meta: dict[str, Any]) -> None:
        errors = [str(e) for e in meta.get("save_errors") or []]
        if errors:
            save_errors.extend(errors)
            _add_artifact({
                "kind": "video", "source": source, "name": "recording_error", "status": "save_failed",
                "reason": "; ".join(errors[:3]), "url": "",
            })
        if meta.get("video_enabled") is False:
            _add_artifact({
                "kind": "video", "source": source, "name": "video", "status": "disabled",
                "reason": "本次执行未开启录屏", "url": "",
            })

    # run.json 保存真实开始时间，脚本试跑与独立复现常在全部结束后才一起入库。
    for source, explicit in files_by_source.items():
        if not source.startswith("run:"):
            continue
        erid = source[4:]
        rdir = run_directory(project_id, erid)
        if rdir.resolve() != rdir or (rdir / "run.json").is_symlink():
            continue
        run = runs_by_source.get(source)
        try:
            record = RunRecord.model_validate_json((rdir / "run.json").read_bytes())
        except (OSError, ValueError):
            record = None
        matches = [o for o in record.outcomes if tc and o.test_point_id == tc.code] if record else []
        outcome = matches[0].outcome if matches else ""
        if any(o.outcome == "failed" for o in matches):
            outcome = "failed"
        add_source(
            source,
            run.kind if run else (record.kind if record else "run"),
            record.started_at if record else (run.started_at if run else None),
            outcome,
        )
        # 多用例批次只取当前用例的文件，避免把其他失败用例的截图当成本次现场。
        paths = {path for o in matches for path in o.evidence}
        scoped = bool(matches and record and len(matches) < len(record.outcomes))
        meta_obj = run.artifacts_meta if run and isinstance(run.artifacts_meta, dict) else {}
        if not meta_obj and not (rdir / "artifacts_meta.json").is_symlink() and (rdir / "artifacts_meta.json").is_file():
            try:
                meta_obj = json.loads((rdir / "artifacts_meta.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta_obj = {}
        add_recording_status(source, meta_obj)
        video_paths: set[str] = set()
        for v in meta_obj.get("videos") or []:
            rel = str(v.get("rel_path") or f"videos/{v.get('name', '')}")
            if scoped and rel not in paths and rel not in explicit:
                continue
            video_paths.add(rel)
            st = str(v.get("status") or "missing")
            f_url, _ = _run_urls(erid, rel, "video")
            exists = (rdir / rel).resolve().is_relative_to(rdir) and (rdir / rel).is_file()
            _add_artifact(
                {
                    "kind": "video",
                    "source": f"run:{erid}",
                    "name": str(v.get("name") or Path(rel).name),
                    "rel_path": rel,
                    "status": st if (st != "available" or exists) else "missing",
                    "url": f_url if (st == "available" and exists) else "",
                    "size_bytes": v.get("size_bytes"),
                    "sha256": v.get("sha256"),
                    "reason": str(v.get("reason") or ""),
                }
            )
        # 优先使用用例清单。旧批次没有清单时才扫描目录。
        if not paths and not scoped and rdir.is_dir():
            for fp in sorted(rdir.rglob("*"))[:120]:
                if fp.is_file() and _classify_artifact_kind(fp.name) != "other":
                    paths.add(str(fp.relative_to(rdir)))
        for rel in sorted((paths | explicit) - video_paths):
            add_file(source, rdir, rel)

    # 扫描探索会话产物
    exp_session_ids = [s.split(":", 1)[1] for s in files_by_source if s.startswith("exploration:")]
    exp_rows: dict[str, ExplorationSessionRow] = {}
    if exp_session_ids:
        for er in db.scalars(select(ExplorationSessionRow).where(
            ExplorationSessionRow.project_id == project_id, ExplorationSessionRow.id.in_(exp_session_ids)
        )):
            exp_rows[er.id] = er
            add_source(f"exploration:{er.id}", "exploration", er.started_at)
    for sid, er in exp_rows.items():
        edir = exploration_directory(er)
        source = f"exploration:{sid}"
        for rel in sorted(files_by_source[source]):
            add_file(source, edir, rel)
        ameta = er.artifacts_meta if isinstance(er.artifacts_meta, dict) else {}
        add_recording_status(source, ameta)
        for v in ameta.get("videos") or []:
            rel = str(v.get("rel_path") or "")
            st = str(v.get("status") or "missing")
            f_url, _ = _exp_urls(sid, rel, "video")
            exists = bool(rel) and (edir / rel).resolve().is_relative_to(edir) and (edir / rel).is_file()
            _add_artifact(
                {
                    "kind": "video",
                    "source": f"exploration:{sid}",
                    "name": str(v.get("name") or Path(rel).name or "video.webm"),
                    "rel_path": rel,
                    "status": "missing" if st == "available" and not exists else st,
                    "url": f_url if (st == "available" and exists) else "",
                    "reason": str(v.get("reason") or ""),
                    "size_bytes": v.get("size_bytes"),
                }
            )
        for tr in ameta.get("traces") or []:
            rel = str(tr.get("rel_path") or "")
            exists = bool(rel) and (edir / rel).resolve().is_relative_to(edir) and (edir / rel).is_file()
            f_url, t_url = _exp_urls(sid, rel, "trace")
            _add_artifact(
                {
                    "kind": "trace",
                    "source": f"exploration:{sid}",
                    "name": str(tr.get("name") or Path(rel).name or "trace.zip"),
                    "rel_path": rel,
                    "status": "available" if exists else "missing",
                    "url": f_url if exists else "",
                    "trace_info_url": t_url if exists else "",
                    "size_bytes": tr.get("size_bytes"),
                }
            )

    if proj is not None and not proj.record_video_on_failure and not video_statuses:
        video_statuses.add("disabled")
        _add_artifact({"kind": "video", "source": "config", "name": "video", "status": "disabled", "reason": "项目已关闭失败录屏开关", "url": ""})

    has_avail = lambda k: any(a["kind"] == k and a["status"] == "available" for a in artifacts)
    missing_evidence: list[str] = []
    if not has_avail("screenshot"):
        missing_evidence.append("缺少失败现场截图（screenshot）")
    if not has_avail("video"):
        if "disabled" in video_statuses:
            missing_evidence.append("未录制视频（项目或环境已关闭录屏）")
        elif "pruned" in video_statuses:
            missing_evidence.append("视频已按通过批次策略清理（pruned）")
        elif "save_failed" in video_statuses:
            missing_evidence.append("视频或 Trace 保存失败（详见 save_errors）")
        else:
            missing_evidence.append("缺少失败录屏视频（可能为纯接口运行或未生成）")
    if not has_avail("trace"):
        missing_evidence.append("缺少 Playwright Trace 文件")
    if not has_avail("http_log"):
        missing_evidence.append("缺少 http.jsonl 网络抓包日志")

    # 合并时间线（观察记录 + HTTP 异常 + 探索步骤）
    timeline: list[dict[str, Any]] = []
    for o in obs:
        timeline.append(
            {
                "kind": "observation",
                "ts": o.created_at.isoformat() if o.created_at else "",
                "title": f"[{o.outcome}] {o.source_kind} ({o.build_id or 'default'})",
                "detail": (o.actual or o.title or "")[:300],
                "level": "error" if o.outcome == "failed" else "info",
            }
        )
    for hp in http_log_paths[:2]:
        try:
            with hp.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if len(timeline) >= 80:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    st_c = int(rec.get("status") or 0)
                    biz = rec.get("business_error")
                    if st_c >= 400 or biz:
                        timeline.append(
                            {
                                "kind": "http",
                                "ts": str(rec.get("ts") or ""),
                                "title": f"HTTP {st_c} {rec.get('method', 'GET')} {str(rec.get('url') or '')[:120]}",
                                "detail": json.dumps(biz, ensure_ascii=False)[:240] if biz else str(rec.get("response_body") or "")[:240],
                                "level": "error",
                            }
                        )
        except OSError:
            pass
    for er in list(exp_rows.values())[:1]:
        for sl in (er.step_logs or [])[-20:]:
            if isinstance(sl, dict):
                timeline.append(
                    {
                        "kind": "ui_step",
                        "ts": str(sl.get("ts") or ""),
                        "title": f"Step {sl.get('step', '?')} {sl.get('action', '')} {str(sl.get('target') or '')[:60]}",
                        "detail": str(sl.get("url") or "")[:160],
                        "level": "warning" if (sl.get("console_errors") or sl.get("failed_requests") or sl.get("business_errors")) else "info",
                    }
                )
    timeline.sort(key=lambda x: str(x.get("ts") or ""))

    suspected = (d.root_cause or "").strip() or (results[0].diagnosis_reasoning if results else "") or ""
    return {
        "defect_id": d.id,
        "defect_code": d.code,
        "headline": f"[{d.code}] {d.title}",
        "severity": d.severity,
        "status": d.status,
        "verification_status": d.verification_status or "",
        "first_failed_assertion": first_failed_assertion,
        "last_passed_assertion": last_passed_assertion,
        "business_context": {
            "project_id": project_id,
            "version_id": d.version_id,
            "build_id": d.build_id or "",
            "fix_build_id": d.fix_build_id or "",
            "verified_build_id": d.verified_build_id or "",
            "test_case_code": tc.code if tc else "",
            "module": tc.module if tc else "",
            "actor": tc.actor if tc else "",
            "surface": (tc.surfaces[0] if (tc and tc.surfaces) else (obs[0].surface if obs else "")),
        },
        "suspected_root_cause": suspected,
        "root_cause_is_speculative": True,
        "save_errors": save_errors,
        "missing_evidence": missing_evidence,
        "sources": sorted(evidence_sources, key=lambda s: s["started_at"] or "", reverse=True),
        "artifacts": artifacts,
        "timeline": timeline,
    }


@router.post("/defects/{defect_id}/reproduce")
def reproduce_defect_endpoint(
    project_id: str,
    version_id: str,
    defect_id: str,
    body: DefectReproduceReq | None = None,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """一键在隔离环境对单个缺陷关联用例发起独立复现运行。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    d = db.get(DefectRow, defect_id)
    if not d or d.project_id != project_id or not scope_contains(scope, d.version_id):
        raise HTTPException(status_code=404, detail="缺陷不存在")
    req = body or DefectReproduceReq()
    links = db.scalars(select(DefectCaseLinkRow).where(DefectCaseLinkRow.defect_id == d.id)).all()
    cids = list(dict.fromkeys(([d.test_case_id] if d.test_case_id else []) + [lk.test_case_id for lk in links]))
    cases = list(db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(cids))).all()) if cids else []
    if not cases:
        raise HTTPException(status_code=400, detail="该缺陷未关联任何自动化测试用例，无法一键复现")
    sel = select_executable_scripts(db, cases)
    missing_dicts = [i.to_dict() for i in sel.missing]
    stale_dicts = [i.to_dict() for i in sel.stale]
    runnable_ids = [c.id for c in cases if c.id in sel.runnable]
    if not runnable_ids:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "缺陷关联用例暂无匹配当前版本与预期哈希的可执行脚本，无法复现",
                "missing_scripts": missing_dicts,
                "stale_scripts": stale_dicts,
            },
        )
    build_id = (req.build_id or d.build_id or "").strip()[:128]
    env_name = (req.environment or "default").strip()[:64] or "default"
    ensure_execution_available(db, project_id, d.version_id, "repro", runnable_ids, build_id, env_name, defect_id=d.id)
    manifest, m_items = create_run_manifest(
        db,
        project_id=project_id,
        version_id=d.version_id,
        cases=cases,
        selection=sel,
        scope_type="repro",
        scope_level="partial",
        build_id=build_id,
        environment=env_name,
        created_by=user.username,
    )
    refresh_manifest_summary(db, manifest, items=m_items)
    run = TestRunRow(
        project_id=project_id,
        version_id=d.version_id,
        manifest_id=manifest.id,
        build_id=build_id,
        environment=env_name,
        kind="repro",
        scope={
            "source": "defect_reproduce",
            "defect_id": d.id,
            "defect_code": d.code,
            "case_ids": runnable_ids,
            "manifest_id": manifest.id,
        },
        status="running",
        model=(req.model or "")[:64],
        triggered_by=user.username,
    )
    db.add(run)
    db.flush()
    task = AgentTaskRow(
        project_id=project_id,
        version_id=d.version_id,
        workflow="test_execution",
        model=(req.model or "")[:64],
        payload={
            "run_id": run.id,
            "case_ids": runnable_ids,
            "kind": "repro",
            "auto_diagnose": bool(req.auto_diagnose),
            "manifest_id": manifest.id,
            "defect_id": d.id,
        },
        created_by=user.username,
    )
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {
        "defect_id": d.id,
        "run_id": run.id,
        "task_id": task.id,
        "manifest_id": manifest.id,
        "case_ids": runnable_ids,
        "missing_scripts": missing_dicts,
        "stale_scripts": stale_dicts,
        "status": task.status,
    }
