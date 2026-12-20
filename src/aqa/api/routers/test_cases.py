"""测试用例管理（按版本）、自定义评审清单、AI 用例设计、AI 用例评审、评审落库（P0/P1 自动进回归池）、脚本生成与回归池管理。"""

from __future__ import annotations

import json
import math
import re
import subprocess
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session, load_only

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, scope_contains, version_label, version_scope
from aqa.case_modes import CHECK_KINDS, regression_kind, requires_browser
from aqa.coordination.dedup import ensure_execution_available, ensure_task_available, generating_case_ids
from aqa.coordination.queue import enqueue_many
from aqa.db.repositories.lists import (
    CASE_COLUMNS,
    case_defect_pairs,
    case_defects,
    latest_case_runs,
    latest_scripts,
    scoped_rows,
)
from aqa.db.session import get_session, storage_root
from aqa.db.sources import source_changes
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    KnowledgeDocRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
    TestResultRow,
    TestReviewRow,
    TestRunRow,
    TestScriptRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import collect_project_repos, lock_requirement_version, next_requirement_number
from aqa.db.utils import next_seq_code as _next_code
from aqa.export_xlsx import (
    RESULT_LABEL,
    build_test_cases_xlsx,
    export_options,
    test_case_to_export_row,
)
from aqa.guard.assertions import analyze_script
from aqa.ingest.legacy_cases import (
    LEGACY_CASE_EXTENSIONS,
    LegacyCasesParseReport,
    filter_legacy_report,
    parse_legacy_cases_files,
    render_legacy_cases_markdown,
)
from aqa.materials import by_case, filenames
from aqa.quality_gates import (
    ScriptSelectionResult,
    compute_script_hash,
    create_run_manifest,
    effective_expected_hash,
    refresh_manifest_summary,
    select_executable_scripts,
)
from aqa.workflows import expectation_hash, match_case_trace
from aqa.workflows.runtime_bridge import _case_to_test_point

router = APIRouter(prefix="/projects/{project_id}", tags=["Test Cases & Review"])


ModuleName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)]


class AssignModuleReq(BaseModel):
    case_ids: list[str] = Field(min_length=1)
    module: ModuleName


class TestCaseIn(BaseModel):
    requirement_id: str | None = None
    title: str = Field(min_length=2, max_length=300)
    module: ModuleName = ""
    dimension: str = Field(default="functional", pattern="^(functional|ux|unit|security|integration)$")
    priority: str = Field(default="P1", pattern="^(P0|P1|P2|P3)$")
    kinds: list[str] = Field(default_factory=lambda: ["api"])
    surfaces: list[str] = Field(default_factory=list)
    actor: str = ""
    actors: list[str] = Field(default_factory=list)
    preconditions: list[str] = Field(default_factory=list)
    setup_steps: list[str] = Field(default_factory=list)
    steps: list[str] = Field(min_length=1)
    teardown_steps: list[str] = Field(default_factory=list)
    expectations: list[dict[str, Any]] = Field(min_length=1)
    rule_ids: list[str] = Field(default_factory=list)
    trace: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    regression_kind: str = Field(default="api", pattern="^(api|ui)$")

    @model_validator(mode="after")
    def validate_modes(self) -> TestCaseIn:
        if any(e.get("check") not in CHECK_KINDS for e in self.expectations):
            raise ValueError("检查点类型必须为 api、ui、db 或 permission")
        if regression_kind(self.kinds, self.expectations, self.dimension) == "ui":
            self.regression_kind = "ui"
        return self


class GenerateReq(BaseModel):
    case_design_concurrency: int | None = Field(default=None, ge=1, le=4)
    defer_review: bool = False
    requirement_id: str | None = None
    custom_prompt: str = ""
    dimensions: list[str] = Field(default_factory=lambda: ["functional", "ux", "unit", "security", "integration"])
    # 不设固定生成条数：由需求复杂度、规则数量、接口/页面覆盖与风险自行决定
    target: int | None = None
    model: str | None = None


class ImportGenerateReq(BaseModel):
    batch_id: str = Field(min_length=12, max_length=64)
    selected_indices: list[int] | None = None
    generation_mode: str = Field(
        default="transform_and_enhance",
        pattern="^(strict_1to1|transform_and_enhance|expand_from_seeds)$",
    )
    requirement_id: str | None = None
    auto_match_requirements: bool = True
    save_to_knowledge: bool = True
    custom_prompt: str = ""
    dimensions: list[str] = Field(default_factory=lambda: ["functional", "ux", "unit", "security", "integration"])
    target: int | None = None
    model: str | None = None


class ReviewTriggerReq(BaseModel):
    requirement_id: str | None = None
    case_ids: list[str] | None = None
    checklist_id: str | None = None
    auto_fix: bool = False
    model: str | None = None


class ApproveBatchReq(BaseModel):
    case_ids: list[str] = Field(min_length=1)
    note: str = ""


class ScriptGenReq(BaseModel):
    case_ids: list[str] = Field(min_length=1)
    kind: str = Field(default="executable", pattern="^(executable|regression_api)$")
    model: str | None = None


class ScriptManualIn(BaseModel):
    filename: str
    source_code: str
    kind: str = Field(default="executable", pattern="^(executable|regression_api)$")
    change_reason: str = "手动编辑"


class BaselineRegressionToggle(BaseModel):
    enabled: bool = True


class BaselineRegressionGenerateReq(BaseModel):
    version_id: str | None = None
    requirement_id: str | None = None
    custom_prompt: str = ""
    model: str | None = None


class BaselineRegressionRunReq(BaseModel):
    case_ids: list[str] = Field(default_factory=list)
    auto_diagnose: bool = True
    model: str | None = None
    build_id: str = ""
    environment: str = "default"


class TestCaseExportReq(BaseModel):
    case_ids: list[str] = Field(default_factory=list)
    requirement_id: str | None = None
    dimension: str | None = None
    priority: str | None = None
    status: str | None = None
    keyword: str = ""
    columns: list[str] = Field(default_factory=list)
    filename: str = ""


class ChecklistIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    prompt_instructions: str = ""
    items: list[dict[str, Any]] = Field(default_factory=list)
    is_default: bool = False


class InheritRegressionReq(BaseModel):
    from_version_id: str


class RegressionToggleReq(BaseModel):
    in_regression: bool
    regression_kind: str | None = Field(default=None, pattern="^(api|ui)$")


class SelectByDiffReq(BaseModel):
    source_version_id: str | None = None
    strategy: str = Field(default="smart", pattern="^(quick|smart|full)$")
    base_ref: str = "HEAD~1"
    base_commit: str | None = Field(default=None, pattern="^[a-fA-F0-9]{7,40}$")
    changed_files: list[str] = Field(default_factory=list)
    include_p0: bool = True


_CASE_SUMMARY_COLUMNS = (*CASE_COLUMNS, TestCaseRow.expectations, TestCaseRow.kinds, TestCaseRow.locked_hash)


def _case_views(
    db: Session, rows: Sequence[TestCaseRow], scope: list[str] | None, *, summary: bool = False
) -> list[dict[str, Any]]:
    if not rows:
        return []
    ids = [c.id for c in rows]
    scripts = latest_scripts(db, ids, summary=summary)
    runs = latest_case_runs(db, rows[0].project_id, scope, ids)
    defects = case_defects(db, rows[0].project_id, scope, ids, summary=summary)
    return [
        {**_render_case(c, scripts.get(c.id), summary=summary), "latest_run": runs.get(c.id), **defects.get(c.id, {})}
        for c in rows
    ]


def _render_case(c: TestCaseRow, script: TestScriptRow | None, *, summary: bool = False) -> dict[str, Any]:
    latest = None
    if script:
        latest = {
            "id": script.id, "version": script.version, "created_at": script.created_at.isoformat(),
            "verification_status": script.verification_status or "passed",
            "verification_note": script.verification_note or "",
        }
        if not summary:
            latest.update(kind=script.kind, filename=script.filename, source_code=script.source_code,
                          assertions=script.assertions or [], change_reason=script.change_reason)
    view = {
        "id": c.id, "code": c.code, "project_id": c.project_id, "version_id": c.version_id,
        "requirement_id": c.requirement_id, "title": c.title, "module": c.module, "dimension": c.dimension,
        "priority": c.priority, "trace": c.trace or {}, "status": c.status, "in_regression": c.in_regression,
        "baseline_regression": bool(c.baseline_regression), "regression_kind": c.regression_kind,
        "version": c.version, "latest_script": latest, "defect_count": 0,
    }
    if summary:
        return view
    return {
        **view, "linked_defects": [], "kinds": c.kinds or [], "surfaces": c.surfaces or [], "actor": c.actor,
        "actors": c.actors or [], "preconditions": c.preconditions or [], "setup_steps": c.setup_steps or [],
        "steps": c.steps or [], "teardown_steps": c.teardown_steps or [], "expectations": c.expectations or [],
        "rule_ids": c.rule_ids or [], "rationale": c.rationale,
        "locked_hash": c.locked_hash, "review_feedback": c.review_feedback,
        "reviewed_by": c.reviewed_by, "reviewed_at": c.reviewed_at.isoformat() if c.reviewed_at else None,
        "created_at": c.created_at.isoformat(),
    }


@router.get("/checklists")
def list_checklists(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    rows = db.scalars(
        select(ReviewChecklistRow)
        .where((ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None)))
        .order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
    ).all()
    return [
        {"id": r.id, "project_id": r.project_id, "name": r.name, "description": r.description,
         "prompt_instructions": r.prompt_instructions, "items": r.items or [], "is_default": r.is_default}
        for r in rows
    ]


@router.post("/checklists")
def create_checklist(project_id: str, body: ChecklistIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = ReviewChecklistRow(project_id=project_id, **body.model_dump())
    db.add(row)
    db.commit()
    return {"id": row.id, "name": row.name, "items": row.items}


@router.put("/checklists/{checklist_id}")
def update_checklist(project_id: str, checklist_id: str, body: ChecklistIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(ReviewChecklistRow, checklist_id)
    if not row or (row.project_id is not None and row.project_id != project_id):
        raise HTTPException(status_code=404, detail="评审清单不存在")
    for k, v in body.model_dump().items():
        setattr(row, k, v)
    db.commit()
    return {"id": row.id, "name": row.name, "items": row.items}


# ---- 版本维度测试用例 CRUD
@router.get("/case-modules")
def list_case_modules(
    project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[str]:
    """项目各版本用例和业务规则中使用过的模块，供新建和归类时复用。"""
    assert_project_access(db, user, project_id)
    modules = select(TestCaseRow.module).where(TestCaseRow.project_id == project_id).union(
        select(BusinessRuleRow.module).where(BusinessRuleRow.project_id == project_id)
    )
    return sorted({name.strip() for name in db.scalars(modules) if name and name.strip()})


@router.patch("/versions/{version_id}/test-cases/module")
def assign_case_module(
    project_id: str, version_id: str, body: AssignModuleReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """只修改归类，保持已评审的步骤、预期和锁定状态。空模块表示取消归类。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    ids = set(body.case_ids)
    result = db.execute(
        update(TestCaseRow)
        .where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id, TestCaseRow.id.in_(ids))
        .values(module=body.module)
    )
    if result.rowcount != len(ids):
        db.rollback()
        raise HTTPException(404, "部分用例不在当前版本中，未修改模块")
    db.commit()
    return {"updated": len(ids), "module": body.module}


@router.get("/versions/{version_id}/test-cases")
def list_test_cases(
    project_id: str, version_id: str, requirement_id: str | None = None,
    status: str | None = None, priority: str | None = None, dimension: str | None = None,
    in_regression: bool | None = None,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0, summary: bool = False,
    has_defect: bool | None = None,
    index_only: bool = False, ids: Annotated[list[str] | None, Query(max_length=100)] = None,
) -> list[dict]:
    """默认返回原完整列表。轻量列表仅取展示字段，详情按 ID 获取。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = scoped_rows(TestCaseRow, project_id, scope)
    if ids is not None:
        stmt = stmt.where(TestCaseRow.id.in_(ids))
    if requirement_id:
        stmt = stmt.where(TestCaseRow.requirement_id == requirement_id)
    if status:
        stmt = stmt.where(TestCaseRow.status == status)
    if priority:
        stmt = stmt.where(TestCaseRow.priority == priority)
    if dimension:
        stmt = stmt.where(TestCaseRow.dimension == dimension)
    if in_regression is not None:
        stmt = stmt.where(TestCaseRow.in_regression.is_(in_regression))
    if has_defect is not None:
        pairs = case_defect_pairs(project_id, scope)
        linked = TestCaseRow.id.in_(select(pairs.c.case_id))
        stmt = stmt.where(linked if has_defect else ~linked)
    stmt = stmt.order_by(TestCaseRow.code, TestCaseRow.id).offset(offset).limit(limit)
    if index_only:
        # 供跨页选择、前端关键词筛选、导出和需求计数复用，不读取脚本或 JSON。
        index = stmt.with_only_columns(
            TestCaseRow.id, TestCaseRow.code, TestCaseRow.title, TestCaseRow.module, TestCaseRow.requirement_id
        )
        return [dict(r) for r in db.execute(index).mappings()]
    if summary:
        stmt = stmt.options(load_only(*_CASE_SUMMARY_COLUMNS, raiseload=True))
    rows = db.scalars(stmt).all()
    views = _case_views(db, rows, scope, summary=summary)
    if summary:
        candidates = [c for c in rows if c.priority == "P0" and c.status == "approved" and not c.baseline_regression]
        readiness = _check_baseline_candidates(db, candidates)
        for view in views:
            if view["id"] in readiness:
                view["baseline_readiness"] = readiness[view["id"]]
    return views


@router.get("/versions/{version_id}/test-cases/export-options")
def get_test_case_export_options(
    project_id: str, version_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    version_scope(db, project_id, version_id)
    return export_options("test_cases")


@router.post("/versions/{version_id}/test-cases/export")
def export_test_cases_xlsx(
    project_id: str, version_id: str, body: TestCaseExportReq,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> Response:
    """按选中项/筛选条件导出测试用例 xlsx（默认使用标准测试用例模板列）。"""
    assert_project_access(db, user, project_id)
    ver, scope = version_scope(db, project_id, version_id)
    stmt = scoped_rows(TestCaseRow, project_id, scope)
    ids = [x for x in dict.fromkeys(str(i).strip() for i in body.case_ids) if x]
    if ids:
        stmt = stmt.where(TestCaseRow.id.in_(ids))
    if body.requirement_id:
        stmt = stmt.where(TestCaseRow.requirement_id == body.requirement_id)
    if body.dimension:
        stmt = stmt.where(TestCaseRow.dimension == body.dimension)
    if body.priority:
        stmt = stmt.where(TestCaseRow.priority == body.priority)
    if body.status:
        stmt = stmt.where(TestCaseRow.status == body.status)
    rows = db.scalars(stmt.order_by(TestCaseRow.code)).all()

    req_ids = {c.requirement_id for c in rows if c.requirement_id}
    req_map = {
        r.id: r
        for r in db.scalars(select(RequirementRow).where(RequirementRow.id.in_(req_ids))).all()
    } if req_ids else {}
    ver_map = {
        v.id: version_label(v)
        for v in db.scalars(select(VersionRow).where(VersionRow.project_id == project_id)).all()
    }
    kw = (body.keyword or "").strip().lower()
    filtered: list[TestCaseRow] = []
    for c in rows:
        req = req_map.get(c.requirement_id) if c.requirement_id else None
        if kw:
            hay = " ".join(
                [
                    str(c.code or ""),
                    str(c.title or ""),
                    str(c.module or ""),
                    str(getattr(req, "code", "") or ""),
                    str(getattr(req, "title", "") or ""),
                ]
            ).lower()
            if kw not in hay:
                continue
        filtered.append(c)

    results_by_case: dict[str, list[str]] = {}
    case_ids_all = [c.id for c in filtered]
    if case_ids_all:
        recent = db.scalars(
            select(TestResultRow)
            .where(TestResultRow.test_case_id.in_(case_ids_all))
            .order_by(TestResultRow.created_at.desc())
        ).all()
        for r in recent:
            if not r.test_case_id:
                continue
            bucket = results_by_case.setdefault(r.test_case_id, [])
            if len(bucket) < 2:
                bucket.append(RESULT_LABEL.get(str(r.outcome or ""), str(r.outcome or "")))

    export_rows: list[dict[str, Any]] = []
    for c in filtered:
        recs = list(reversed(results_by_case.get(c.id, [])))
        r1 = recs[0] if len(recs) > 0 else ""
        r2 = recs[1] if len(recs) > 1 else ""
        export_rows.append(
            test_case_to_export_row(
                c,
                version_name=ver_map.get(c.version_id, version_label(ver)),
                requirement=req_map.get(c.requirement_id) if c.requirement_id else None,
                round1=r1,
                round2=r2,
            )
        )
    from aqa.api.routers.runs_defects import _safe_xlsx_filename

    filename = _safe_xlsx_filename(body.filename, f"{version_label(ver)}-测试用例")
    data = build_test_cases_xlsx(export_rows, body.columns or None)
    headers = {
        "Content-Disposition": f"attachment; filename=\"test_cases.xlsx\"; filename*=UTF-8''{quote(filename)}",
        "X-Export-Count": str(len(export_rows)),
    }
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@router.get("/versions/{version_id}/test-cases/{case_id}")
def get_test_case(
    project_id: str, version_id: str, case_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.scalar(scoped_rows(TestCaseRow, project_id, scope).where(TestCaseRow.id == case_id))
    if row is None:
        raise HTTPException(404, "测试用例不存在")
    return _case_views(db, [row], scope)[0]


@router.post("/versions/{version_id}/test-cases")
def create_test_case(
    project_id: str, version_id: str, body: TestCaseIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    proj = assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    code = _next_code(db, TestCaseRow, project_id, f"TP-{proj.code}")
    row = TestCaseRow(
        code=code, project_id=project_id, version_id=version_id, status="in_review",
        created_by={"workflow": "manual", "user": user.username}, **body.model_dump(),
    )
    db.add(row)
    db.commit()
    return _case_views(db, [row], [version_id])[0]


@router.put("/versions/{version_id}/test-cases/{case_id}")
def update_test_case(
    project_id: str, version_id: str, case_id: str, body: TestCaseIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.get(TestCaseRow, case_id)
    if not row or row.project_id != project_id or not scope_contains(scope, row.version_id):
        raise HTTPException(status_code=404, detail="测试用例不存在")
    was_approved = row.status == "approved"
    for k, v in body.model_dump().items():
        setattr(row, k, v)
    if was_approved:
        # 人工修改已锁定用例会升级版本号并回退待审重新锁定
        row.version += 1
        row.status = "in_review"
        row.locked_hash = None
    db.commit()
    return _case_views(db, [row], scope)[0]


@router.delete("/versions/{version_id}/test-cases/{case_id}")
def delete_test_case(project_id: str, version_id: str, case_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.get(TestCaseRow, case_id)
    if row and row.project_id == project_id and scope_contains(scope, row.version_id):
        db.delete(row)
        db.commit()
    return {"deleted": case_id}


# ---- AI 用例设计、AI 用例评审与人工关卡 ① 落库锁定（P0/P1 自动入回归）
@router.post("/versions/{version_id}/test-cases/generate")
def trigger_generate(
    project_id: str, version_id: str, body: GenerateReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req = db.get(RequirementRow, req_id)
        if not req or req.version_id != version_id:
            raise HTTPException(status_code=404, detail="需求不存在")
    payload = body.model_dump()
    payload["requirement_id"] = req_id
    payload["custom_prompt"] = (body.custom_prompt or "").strip()
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="case_design",
        model=body.model or "", payload=payload, created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {"task_id": task.id, "status": task.status}


_SAFE_BATCH_ID_RE = re.compile(r"^[a-f0-9]{12,36}$")


def _safe_upload_filename(raw_name: str | None, idx: int) -> str:
    base = Path(raw_name or f"cases_{idx}.xlsx").name
    cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._\-()（）【】\s]+", "_", base).strip()
    return cleaned or f"cases_{idx}.xlsx"


_OTHER_PLATFORM_REQ_TOKENS = ("运管", "员工端", "小程序", "招采卫士", "AI供应商", "低代码", "采购方")


def _resolve_primary_requirement(req_code: str, req_title: str) -> tuple[str, str]:
    """拆解 CodeArts 等表中逗号拼接的多需求编号/名称，选出最干净的主需求 (code, title)。"""
    raw_code = (req_code or "").strip()
    raw_title = (req_title or "").strip()
    codes = [c.strip() for c in raw_code.split(",") if c.strip()]
    titles = [t.strip() for t in raw_title.split(",") if t.strip()]

    if codes and len(codes) == len(titles):
        pairs = list(zip(codes, titles, strict=False))
    elif codes:
        pairs = [(codes[0], titles[0] if titles else raw_title)]
    elif titles:
        pairs = [("", titles[0])]
    else:
        return ("", "")

    def _pair_score(item: tuple[int, tuple[str, str]]) -> tuple[int, int, int, int]:
        idx, (c, t) = item
        has_qg = 1 if "企管" in t else 0
        not_other_only = (
            0
            if (not has_qg and any(tok in t for tok in _OTHER_PLATFORM_REQ_TOKENS))
            else 1
        )
        is_ir = 1 if c.upper().startswith("IR") else 0
        return (has_qg, not_other_only, is_ir, -idx)

    _, (picked_c, picked_t) = max(enumerate(pairs), key=_pair_score)
    return (picked_c[:48], (picked_t or picked_c)[:256])


@router.post("/versions/{version_id}/test-cases/import-preview")
async def preview_import_legacy_cases(
    project_id: str,
    version_id: str,
    files: list[UploadFile] = File(...),
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """上传历史测试用例文件（Excel/CSV/XMind/Word/Markdown/JSON），即时结构化解析并返回预览与批次号。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    if not files:
        raise HTTPException(status_code=400, detail="请至少上传一个历史测试用例文件")

    supported_str = " / ".join(sorted(LEGACY_CASE_EXTENSIONS))
    for uf in files:
        fname = _safe_upload_filename(uf.filename, 1)
        ext = Path(fname).suffix.lower()
        if ext not in LEGACY_CASE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件格式「{ext or fname}」，目前支持：{supported_str}",
            )

    batch_id = uuid.uuid4().hex
    batch_dir = storage_root() / project_id / "imported_cases" / batch_id
    raw_dir = batch_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    saved_entries: list[tuple[str, Path]] = []
    for idx, uf in enumerate(files, start=1):
        display_name = Path(uf.filename or f"cases_{idx}.xlsx").name
        safe_name = _safe_upload_filename(display_name, idx)
        dest = raw_dir / f"{idx:02d}_{safe_name}"
        dest.write_bytes(await uf.read())
        saved_entries.append((display_name, dest))

    report = parse_legacy_cases_files(saved_entries)
    if not report.cases and not report.unstructured_docs:
        err_details = "；".join(
            f"{f['filename']}: {f['error']}" for f in report.files if f.get("error")
        )
        raise HTTPException(
            status_code=400,
            detail=f"未解析到有效的历史测试用例内容（{err_details or '请检查文件内容是否为空'}）",
        )

    legacy_md = render_legacy_cases_markdown(report)
    (batch_dir / "parsed_report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (batch_dir / "legacy_cases.md").write_text(legacy_md, encoding="utf-8")

    return {
        "batch_id": batch_id,
        "files": report.files,
        "total_cases": len(report.cases),
        "unstructured_doc_count": len(report.unstructured_docs),
        "stats": report.stats,
        "detected_requirements": report.detected_requirements,
        "cases_preview": [c.to_dict() for c in report.cases[:5000]],
    }


@router.post("/versions/{version_id}/test-cases/import-generate")
def trigger_import_generate(
    project_id: str,
    version_id: str,
    body: ImportGenerateReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """根据已预览解析的历史测试用例批次，触发 AI 智能体生成本平台标准测试用例。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    if not _SAFE_BATCH_ID_RE.fullmatch(body.batch_id.strip()):
        raise HTTPException(status_code=400, detail="无效的导入批次编号")

    batch_id = body.batch_id.strip()
    batch_dir = storage_root() / project_id / "imported_cases" / batch_id
    parsed_path = batch_dir / "parsed_report.json"
    if not parsed_path.exists():
        raise HTTPException(status_code=404, detail="导入批次不存在或已过期，请重新上传文件")

    raw_report = json.loads(parsed_path.read_text(encoding="utf-8"))
    report = LegacyCasesParseReport.from_dict(raw_report)
    filtered = filter_legacy_report(report, body.selected_indices)
    if not filtered.cases and not filtered.unstructured_docs:
        raise HTTPException(status_code=400, detail="请至少勾选一条历史测试用例，或确认上传文件包含有效内容")

    # 同一批次共用 selected_report.json，写文件和同步需求前先检查。
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="case_import",
        model=body.model or "", payload={"batch_id": batch_id}, created_by=user.username,
    )
    ensure_task_available(db, task)
    selected_md = render_legacy_cases_markdown(filtered)
    (batch_dir / "selected_report.json").write_text(
        json.dumps(filtered.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (batch_dir / "selected_cases.md").write_text(selected_md, encoding="utf-8")

    # 可选同步归档至项目知识库（category = history_case），幂等防重
    knowledge_source_tag = f"imported_cases/{batch_id}"
    if body.save_to_knowledge:
        existing_kd = db.scalar(
            select(KnowledgeDocRow).where(
                KnowledgeDocRow.project_id == project_id,
                KnowledgeDocRow.source_file == knowledge_source_tag,
            )
        )
        if not existing_kd:
            fnames = [str(f.get("filename") or "") for f in filtered.files if f.get("filename")]
            kd_title = f"历史测试用例：{', '.join(fnames[:3])}"[:200] if fnames else f"历史测试用例批次 {batch_id[:8]}"
            db.add(
                KnowledgeDocRow(
                    project_id=project_id,
                    title=kd_title,
                    category="history_case",
                    content_md=selected_md,
                    source_file=knowledge_source_tag,
                    updated_by=user.username,
                )
            )

    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req_row = db.get(RequirementRow, req_id)
        if not req_row or req_row.version_id != version_id:
            raise HTTPException(status_code=404, detail="指定的目标需求不存在")

    legacy_to_req_id: dict[str, str] = {}
    synced_requirements: list[dict[str, Any]] = []

    if not req_id and body.auto_match_requirements and filtered.cases:
        # 同一版本的并发导入可能同时生成需求编号，先锁版本再建立匹配表，空版本也能串行分配。
        lock_requirement_version(db, version_id)
        existing_reqs = db.scalars(
            select(RequirementRow).where(
                RequirementRow.project_id == project_id,
                RequirementRow.version_id == version_id,
            ).with_for_update()
        ).all()
        by_code: dict[str, RequirementRow] = {
            r.code.strip().lower(): r for r in existing_reqs if (r.code or "").strip()
        }
        by_title: dict[str, RequirementRow] = {
            r.title.strip(): r for r in existing_reqs if (r.title or "").strip()
        }

        req_groups: dict[tuple[str, str], list[Any]] = {}
        for item in filtered.cases:
            rc, rt = _resolve_primary_requirement(item.req_code, item.req_title)
            if rc or rt:
                req_groups.setdefault((rc, rt), []).append(item)

        # 预留本批次明确指定的编号，避免无编号需求误关联到同批的另一条需求。
        req_seq = next_requirement_number([*by_code, *(code for code, _ in req_groups)])
        synced_by_req_id: dict[str, dict[str, Any]] = {}
        for (rc, rt), group_items in req_groups.items():
            matched_req = (by_code.get(rc.lower()) if rc else None) or (by_title.get(rt) if rt else None)
            created_flag = False
            if not matched_req:
                new_code = rc[:48] if rc else f"REQ-{req_seq:03d}"
                if not rc:
                    req_seq += 1
                if new_code.lower() in by_code:
                    matched_req = by_code[new_code.lower()]
                else:
                    new_title = (rt or rc)[:256]
                    ac_bullets = "\n".join(f"- [{it.ref_key}] {it.title}" for it in group_items[:20])
                    matched_req = RequirementRow(
                        project_id=project_id,
                        version_id=version_id,
                        code=new_code,
                        title=new_title,
                        summary=f"由导入历史测试用例自动同步（关联 {len(group_items)} 条历史用例）",
                        acceptance_criteria_md=ac_bullets,
                        status="active",
                        created_by=user.username,
                    )
                    db.add(matched_req)
                    db.flush()
                    if matched_req.code.strip():
                        by_code[matched_req.code.strip().lower()] = matched_req
                    if matched_req.title.strip():
                        by_title[matched_req.title.strip()] = matched_req
                    created_flag = True

            if matched_req.id in synced_by_req_id:
                synced_by_req_id[matched_req.id]["case_count"] += len(group_items)
            else:
                entry = {
                    "id": matched_req.id,
                    "code": matched_req.code,
                    "title": matched_req.title,
                    "created": created_flag,
                    "case_count": len(group_items),
                }
                synced_by_req_id[matched_req.id] = entry
                synced_requirements.append(entry)
            for it in group_items:
                for key in (it.ref_key, it.ref_key.lower(), f"#{it.index}", it.legacy_code, it.legacy_code.lower()):
                    if key:
                        legacy_to_req_id[key] = matched_req.id

    n_cases = len(filtered.cases)
    if body.target is not None:
        resolved_target = max(1, min(int(body.target), 2500))
    elif body.generation_mode == "strict_1to1":
        resolved_target = max(1, n_cases) if n_cases else 15
    elif body.generation_mode == "expand_from_seeds":
        resolved_target = (
            max(15, min(2500, math.ceil(n_cases * 1.5) if n_cases > 60 else n_cases * 2))
            if n_cases
            else 20
        )
    else:
        resolved_target = (
            max(n_cases, min(2500, math.ceil(n_cases * 1.15) if n_cases > 60 else math.ceil(n_cases * 1.25)))
            if n_cases
            else 15
        )

    task_payload: dict[str, Any] = {
        "batch_id": batch_id,
        "generation_mode": body.generation_mode,
        "requirement_id": req_id,
        "legacy_to_req_id": legacy_to_req_id,
        "imported_count": n_cases,
        "selected_indices": [c.index for c in filtered.cases],
        "dimensions": list(body.dimensions or ["functional", "ux", "unit", "security", "integration"]),
        "target": resolved_target,
        "custom_prompt": (body.custom_prompt or "").strip(),
        "model": body.model or None,
    }
    task.payload = task_payload
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {
        "task_id": task.id,
        "status": task.status,
        "batch_id": batch_id,
        "imported_count": n_cases,
        "target": resolved_target,
        "synced_requirements": synced_requirements,
    }


@router.post("/versions/{version_id}/test-cases/review")
def trigger_review(
    project_id: str, version_id: str, body: ReviewTriggerReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req = db.get(RequirementRow, req_id)
        if not req or req.version_id != version_id:
            raise HTTPException(status_code=404, detail="需求不存在")
    payload = body.model_dump()
    payload["requirement_id"] = req_id
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="case_review",
        model=body.model or "", payload=payload, created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {"task_id": task.id, "status": task.status}


@router.get("/versions/{version_id}/reviews")
def list_reviews(
    project_id: str, version_id: str, requirement_id: str | None = None,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[dict]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = select(TestReviewRow).where(TestReviewRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(TestReviewRow.version_id.in_(scope))
    if requirement_id:
        stmt = stmt.where(TestReviewRow.requirement_id == requirement_id)
    rows = db.scalars(stmt.order_by(TestReviewRow.created_at.desc())).all()
    return [
        {"id": r.id, "requirement_id": r.requirement_id, "checklist_id": r.checklist_id, "model": r.model,
         "summary": r.summary, "items": r.items or [], "missing_scenarios": r.missing_scenarios or [],
         "created_at": r.created_at.isoformat()}
        for r in rows
    ]


@router.post("/versions/{version_id}/test-cases/approve")
def approve_and_lock_cases(
    project_id: str, version_id: str, body: ApproveBatchReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """评审通过并落库为可执行用例：计算 SHA-256 锁定预期，优先级 P0/P1 自动纳入版本回归测试用例列表。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    now = datetime.now(UTC)
    approved_codes: list[str] = []
    regression_added: list[str] = []
    for cid in body.case_ids:
        tc = db.get(TestCaseRow, cid)
        if not tc or tc.project_id != project_id or not scope_contains(scope, tc.version_id):
            continue
        if tc.status == "approved":
            continue  # 混选时保留已生效用例的原确认人和时间。
        tc.status = "approved"
        tc.locked_hash = expectation_hash(tc.expectations or [])
        tc.reviewed_by = user.username
        tc.reviewed_at = now
        if tc.priority in ("P0", "P1"):
            tc.in_regression = True
            regression_added.append(tc.code)
        approved_codes.append(tc.code)
    db.commit()
    return {"approved": approved_codes, "added_to_regression": regression_added}


@router.post("/versions/{version_id}/regression/inherit")
def inherit_regression_cases(
    project_id: str, version_id: str, body: InheritRegressionReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """将上一版本的 P0/P1 回归用例及匹配的自动化脚本继承到当前版本。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    assert_writable_version(db, project_id, body.from_version_id)
    existing_codes = set(
        db.scalars(select(TestCaseRow.code).where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)).all()
    )
    prev_cases = db.scalars(
        select(TestCaseRow).where(
            TestCaseRow.project_id == project_id, TestCaseRow.version_id == body.from_version_id,
            TestCaseRow.in_regression.is_(True), TestCaseRow.status == "approved",
        )
    ).all()
    scripts = select_executable_scripts(
        db, [c for c in prev_cases if c.code not in existing_codes], preferred_kind="regression_api"
    ).runnable
    copied: list[str] = []
    for old in prev_cases:
        if old.code in existing_codes:
            continue
        # 继承用例保留编号和评审快照，需求归属留空，避免在新版本中引用旧版本的需求。
        new_tc = TestCaseRow(
            code=old.code, project_id=project_id, version_id=version_id, requirement_id=None,
            title=old.title, module=old.module, dimension=old.dimension, priority=old.priority,
            kinds=old.kinds, surfaces=old.surfaces, actor=old.actor, actors=old.actors,
            preconditions=old.preconditions, setup_steps=old.setup_steps, steps=old.steps,
            teardown_steps=old.teardown_steps, expectations=old.expectations, rule_ids=old.rule_ids,
            trace=old.trace or {},
            rationale=old.rationale, status="approved", in_regression=True, regression_kind="ui" if requires_browser(old) else "api",
            version=old.version, locked_hash=old.locked_hash, reviewed_by=old.reviewed_by, reviewed_at=old.reviewed_at,
            created_by={"inherited_from_version": body.from_version_id},
        )
        db.add(new_tc)
        db.flush()
        # 复制后的脚本从版本 1 开始，保留用例版本和预期绑定。
        prev_script = scripts.get(old.id)
        if prev_script:
            db.add(
                TestScriptRow(
                    test_case_id=new_tc.id,
                    test_case_version=prev_script.test_case_version,
                    expected_hash=prev_script.expected_hash or effective_expected_hash(old),
                    script_hash=prev_script.script_hash or compute_script_hash(prev_script.source_code),
                    kind=prev_script.kind, version=1,
                    filename=prev_script.filename, source_code=prev_script.source_code, assertions=prev_script.assertions,
                    verification_status=prev_script.verification_status or "passed",
                    verification_note=prev_script.verification_note or "",
                    change_reason=f"继承自版本 {body.from_version_id}",
                    created_by={"user": user.username, "materials": (prev_script.created_by or {}).get("materials", [])},
                )
            )
        copied.append(old.code)
    db.commit()
    return {"inherited": copied, "count": len(copied)}


@router.patch("/versions/{version_id}/test-cases/{case_id}/regression")
def toggle_case_regression(
    project_id: str, version_id: str, case_id: str, body: RegressionToggleReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """手动移入/移出版本回归列表，或切换接口回归/页面回归方式。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    tc = db.get(TestCaseRow, case_id)
    if not tc or tc.project_id != project_id or not scope_contains(scope, tc.version_id):
        raise HTTPException(status_code=404, detail="测试用例不存在")
    tc.in_regression = body.in_regression
    if body.regression_kind:
        if body.regression_kind == "api" and regression_kind(tc.kinds, tc.expectations, tc.dimension) == "ui":
            raise HTTPException(422, "包含页面操作的用例不可切换为纯接口回归")
        tc.regression_kind = body.regression_kind
    db.commit()
    return _case_views(db, [tc], scope)[0]


@router.post("/versions/{version_id}/regression/select-by-diff")
def select_regression_by_diff(
    project_id: str, version_id: str, body: SelectByDiffReq,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict[str, Any]:
    """根据关联代码仓库的近期改动文件（或手动粘贴的改动文件清单）智能圈选受影响的回归用例 + P0 核心必跑用例。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    from aqa.api.version_scope import get_version
    source_version = body.source_version_id or version_id
    get_version(db, project_id, source_version)
    repo_entries = collect_project_repos(db, project_id, source_version)
    changed_files: list[str] = [f.strip() for f in body.changed_files if f.strip()]
    changed_surfaces: set[str] = set()
    repo_notes: list[str] = []

    from aqa.db.sources import snapshot_root
    from aqa.ingest.history import history
    from aqa.ingest.impact import commit_range, impact, scan_apis

    if body.base_commit:
        if changed_files:
            raise HTTPException(422, "提交范围和手填路径请只选择一个")
        revisions = [(repo, history(snapshot_root(repo["snapshot_id"]))) for repo in repo_entries if repo.get("snapshot_id")]
        try:
            delta_info = commit_range([h for _, items in revisions for h in items], body.base_commit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        selected = next(repo for repo, items in revisions if any(h.get("head") == delta_info["head"] for h in items))
        tag = selected["surface_code"] or selected["name"]
        if selected["surface_code"]:
            changed_surfaces.add(tag)
        changed_files = [f"{tag}:{file}" for file in delta_info["files"]]
        repo_notes.append(f"{tag} {delta_info['base'][:8]} → {delta_info['head'][:8]}，第一父链 {delta_info['count']} 次提交触及路径与工作区改动的并集")
        repo_entries = [selected]
    elif not changed_files:
        for repo in repo_entries:
            if not repo["local_path"]:
                continue
            if repo.get("snapshot_id"):
                delta = source_changes(repo["snapshot_id"])
                files = [path for paths in delta.values() for path in paths]
                base = repo["comparison"]["base_version"] or "首次导入"
                repo_notes.append(f"{repo['name']}：版本包对比 {base}，共 {len(files)} 个文件变化")
                if not files:
                    continue
            else:
                rp = Path(repo["local_path"])
                if not (rp / ".git").exists():
                    repo_notes.append(f"{repo['name']}：路径未初始化 Git 仓库（{repo['local_path']}）")
                    continue
                r = subprocess.run(
                    ["git", "-c", "safe.directory=*", "-C", str(rp), "diff", "--name-only", body.base_ref],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                files = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []
                if not files:
                    r2 = subprocess.run(
                        ["git", "-c", "safe.directory=*", "-C", str(rp), "status", "--porcelain"],
                        capture_output=True, text=True, timeout=10, check=False,
                    )
                    files = [ln[3:].strip() for ln in r2.stdout.splitlines() if len(ln) > 3]
            if files:
                if repo["surface_code"]:
                    changed_surfaces.add(repo["surface_code"])
                tag = repo["surface_code"] or repo["name"]
                changed_files.extend(f"{tag}:{f}" for f in files)
                repo_notes.append(f"{repo['name']}：检测到 {len(files)} 个改动文件")
            else:
                repo_notes.append(f"{repo['name']}：未检测到相对 {body.base_ref} 的代码改动")

    target_ver = db.get(VersionRow, version_id)
    baseline = bool(target_ver and target_ver.project_id == project_id and getattr(target_ver, "is_baseline", False))
    reg_stmt = select(TestCaseRow).where(TestCaseRow.project_id == project_id)
    if baseline:
        # 基线核心回归池：跨子版本，使用 baseline_regression 标记
        reg_stmt = reg_stmt.where(TestCaseRow.baseline_regression.is_(True))
    else:
        reg_stmt = reg_stmt.where(TestCaseRow.in_regression.is_(True))
        if scope is not None:
            reg_stmt = reg_stmt.where(TestCaseRow.version_id.in_(scope))
    reg_cases = db.scalars(reg_stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all()
    rules = {r.id: r for r in db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)).all()}

    stop_words = {"src", "app", "api", "web", "views", "pages", "index", "main", "test", "tests", "com", "java", "py", "ts", "tsx", "vue", "js", "json", "md", "yaml", "yml"}
    tokens = {
        seg.lower()
        for f in changed_files
        for seg in re.split(r"[:/\\._-]+", f)
        if len(seg) >= 2 and seg.lower() not in stop_words
    }

    affected = impact(db, project_id, changed_files, scan_apis(project_id, repo_entries) if changed_files else [])
    related = set(affected.pop("case_ids", []))
    scored_items: list[tuple[int, dict[str, Any]]] = []
    for tc in reg_cases:
        reasons: list[str] = []
        trace_hits = match_case_trace(tc.trace, changed_files)
        # 也合并关联业务规则上的 trace 溯源
        for rid in tc.rule_ids or []:
            rule_obj = rules.get(rid)
            if rule_obj and rule_obj.trace:
                r_hits = match_case_trace(rule_obj.trace, changed_files)
                for k in ("code_refs", "api_endpoints", "db_tables"):
                    for val in r_hits[k]:
                        if val not in trace_hits[k]:
                            trace_hits[k].append(val)

        has_trace_hit = tc.id in related
        if has_trace_hit:
            reasons.append("命中改动文件、接口声明或关联规则")
        if trace_hits["code_refs"]:
            has_trace_hit = True
            reasons.append(f"命中源码溯源 trace：{', '.join(trace_hits['code_refs'][:4])}")
        if trace_hits["api_endpoints"]:
            has_trace_hit = True
            reasons.append(f"命中接口溯源 trace：{', '.join(trace_hits['api_endpoints'][:4])}")
        if trace_hits["db_tables"]:
            has_trace_hit = True
            reasons.append(f"命中库表溯源 trace：{', '.join(trace_hits['db_tables'][:4])}")

        if body.strategy == "full":
            reasons.append("全量回归")
        if (body.include_p0 or body.strategy == "quick") and tc.priority == "P0":
            reasons.append("P0 核心必跑")
        hit_surfaces = [sc for sc in (tc.surfaces or []) if sc in changed_surfaces]
        if hit_surfaces and body.strategy == "smart":
            reasons.append(f"涉及改动端：{', '.join(hit_surfaces)}")

        # 仅在未命中精确 trace 时回退至关键词匹配
        if not has_trace_hit and body.strategy == "smart":
            rule_text = " ".join(f"{rules[rid].title} {rules[rid].module} {rules[rid].content}" for rid in (tc.rule_ids or []) if rid in rules)
            haystack = f"{tc.module} {tc.title} {tc.rationale} {' '.join(tc.steps or [])} {rule_text}".lower()
            hit_tokens = sorted({t for t in tokens if t in haystack})
            if hit_tokens:
                reasons.append(f"命中改动关键词：{', '.join(hit_tokens[:4])}")

        if reasons:
            rank = 0 if has_trace_hit else (1 if (body.include_p0 and tc.priority == "P0") else 2)
            scored_items.append(
                (
                    rank,
                    {
                        "case_id": tc.id,
                        "code": tc.code,
                        "title": tc.title,
                        "priority": tc.priority,
                        "reasons": reasons,
                        "match_source": "trace" if has_trace_hit else ("p0" if tc.priority == "P0" and body.include_p0 else "keyword"),
                    },
                )
            )

    scored_items.sort(key=lambda pair: pair[0])
    items = [it for _, it in scored_items]
    matched_ids = [it["case_id"] for it in items]

    return {
        "impact": affected,
        "changed_files": changed_files,
        "matched_case_ids": matched_ids,
        "items": items,
        "total_regression": len(reg_cases),
        "repo_notes": repo_notes,
    }


# ---- 基线核心回归池（跨子版本，只收 P0；由用户手动加入）
def _baseline_version_for_project(db: Session, project_id: str) -> VersionRow:
    v = db.scalar(
        select(VersionRow).where(
            VersionRow.project_id == project_id,
            VersionRow.is_baseline.is_(True),
        )
    )
    if not v:
        raise HTTPException(status_code=404, detail="项目尚未创建「全部版本」汇总视图")
    return v


def _check_baseline_candidates(db: Session, cases: list[TestCaseRow]) -> dict[str, dict]:
    selection = select_executable_scripts(db, cases, preferred_kind="regression_api", metadata_only=True)
    return _baseline_readiness(cases, selection)


def _baseline_readiness(cases: Sequence[TestCaseRow], selection: ScriptSelectionResult) -> dict[str, dict]:
    """候选、加入和执行共用准入规则。脚本能验证产品缺陷也属于可用。"""
    issues = {i.case_id: i for i in [*selection.missing, *selection.stale]}
    result = {}
    for tc in cases:
        script = selection.ready.get(tc.id)
        if tc.status != "approved":
            status, reason = "unapproved", "用例待评审，请先在「测试用例」中确认生效"
        elif tc.priority != "P0":
            status, reason = "not_p0", "只有 P0 用例可以加入核心回归"
        elif tc.id in issues:
            issue = issues[tc.id]
            status = "missing" if issue.reason_code == "SCRIPT_MISSING" else "stale"
            reason = {
                "SCRIPT_MISSING": "请在「测试用例」中生成并验证脚本",
                "SCRIPT_STALE_KIND": "用例需要页面操作，请更新为浏览器脚本",
                "SCRIPT_STALE_HASH": "预期结果已变更，请更新并验证脚本",
                "SCRIPT_STALE_MATERIALS": "测试文件已变更，请更新并验证脚本",
                "SCRIPT_STALE_VERSION": "用例已更新，请重新验证对应版本的脚本",
            }.get(issue.reason_code, issue.detail)
        elif not script or script.verification_status not in {"passed", "product_defect"}:
            status, reason = "unverified", "脚本尚未通过运行验证，请前往「测试用例」完成验证"
        else:
            status = "product_defect" if script.verification_status == "product_defect" else "ready"
            reason = ""
        result[tc.id] = {
            "runnable": not reason, "status": status, "reason": reason,
            "script_version": script.version if script and not reason else None,
        }
    return result


@router.get("/baseline-regression")
def list_baseline_regression(
    project_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
    summary: bool = False,
) -> dict[str, Any]:
    """基线核心回归池：跨子版本汇总手动加入的 P0 用例，并给出可加入的候选 P0。"""
    assert_project_access(db, user, project_id)
    baseline = _baseline_version_for_project(db, project_id)
    stmt = select(TestCaseRow)
    if summary:
        stmt = stmt.options(load_only(*_CASE_SUMMARY_COLUMNS, raiseload=True))
    items = db.scalars(
        stmt
        .where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.baseline_regression.is_(True),
        )
        .order_by(TestCaseRow.code)
    ).all()
    candidates = db.scalars(
        stmt
        .where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.version_id != baseline.id,
            TestCaseRow.priority == "P0",
            TestCaseRow.status == "approved",
            TestCaseRow.baseline_regression.is_(False),
        )
        .order_by(TestCaseRow.created_at.desc())
    ).all()
    rows = [*items, *candidates]
    readiness = _check_baseline_candidates(db, rows)
    # 先核验再截取，避免未就绪的用例占满候选名额。
    eligible = [tc for tc in candidates if readiness[tc.id]["runnable"]][:300]
    views = _case_views(db, [*items, *eligible], None, summary=summary)
    for view in views:
        view["baseline_readiness"] = readiness[view["id"]]
    return {
        "baseline_version": {"id": baseline.id, "name": baseline.name},
        "items": views[:len(items)],
        "candidates": views[len(items):],
    }


@router.patch("/baseline-regression/{case_id}")
def toggle_baseline_regression(
    project_id: str,
    case_id: str,
    body: BaselineRegressionToggle,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    assert_project_access(db, user, project_id)
    tc = db.get(TestCaseRow, case_id)
    if not tc or tc.project_id != project_id:
        raise HTTPException(status_code=404, detail="测试用例不存在")
    if body.enabled:
        if tc.version_id == _baseline_version_for_project(db, project_id).id:
            raise HTTPException(400, "只能从子版本加入核心回归用例")
        state = _check_baseline_candidates(db, [tc])[tc.id]
        if not state["runnable"]:
            raise HTTPException(400, state["reason"])
    tc.baseline_regression = body.enabled
    db.commit()
    return _case_views(db, [tc], None)[0]


@router.post("/baseline-regression/generate")
def generate_baseline_regression_cases(
    project_id: str,
    body: BaselineRegressionGenerateReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """在指定子版本中调用 test-design 技能生成 P0 核心回归候选用例。

    生成结果落在子版本，评审通过后由用户手动加入基线核心回归池。
    """
    assert_project_access(db, user, project_id)
    _baseline_version_for_project(db, project_id)

    target: VersionRow | None = None
    requested = (body.version_id or "").strip()
    if requested:
        target = db.get(VersionRow, requested)
        if not target or target.project_id != project_id:
            raise HTTPException(status_code=404, detail="目标子版本不存在")
        if getattr(target, "is_baseline", False):
            raise HTTPException(status_code=400, detail="请先选择子版本，用来保存 AI 生成的用例。")
    else:
        target = db.scalar(
            select(VersionRow)
            .where(
                VersionRow.project_id == project_id,
                VersionRow.status == "active",
                VersionRow.is_baseline.is_(False),
            )
            .order_by(VersionRow.created_at.desc())
        )
    if not target:
        raise HTTPException(status_code=400, detail="请先新建一个子版本，再生成核心回归用例")

    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req = db.get(RequirementRow, req_id)
        if not req or req.project_id != project_id or req.version_id != target.id:
            raise HTTPException(status_code=404, detail="目标需求不存在或不属于目标子版本")

    regression_prompt = (
        "【基线核心回归用例生成】请调用 test-design 技能，为项目基线核心回归池设计 P0 级高价值用例。\n"
        "- 聚焦：核心业务主流程、历史高频缺陷模式、权限红线/越权、金额与库存一致性、状态机关键流转、跨端联动。\n"
        "- 不设固定生成条数：按需求/模块复杂度、接口与页面覆盖范围、风险与状态组合自行决定数量；覆盖完整优先。\n"
        "- 每条用例必须可直接执行、断言可判定、带真实 trace，并写清 setup_steps/teardown_steps。\n"
        "- 生成结果先落在指定子版本，人工评审通过后再手动加入基线核心回归池。\n"
    )
    custom_prompt = (body.custom_prompt or "").strip()
    full_prompt = f"{regression_prompt}\n{custom_prompt}".strip()

    task = AgentTaskRow(
        project_id=project_id,
        version_id=target.id,
        workflow="case_design",
        model=(body.model or "").strip(),
        payload={
            "requirement_id": req_id,
            "dimensions": ["functional", "ux", "unit", "security", "integration"],
            "target": 0,
            "custom_prompt": full_prompt,
        },
        created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {
        "task_id": task.id,
        "status": task.status,
        "version_id": target.id,
        "version_name": target.name,
        "baseline_version_id": _baseline_version_for_project(db, project_id).id,
    }


@router.post("/baseline-regression/run")
def run_baseline_regression(
    project_id: str,
    body: BaselineRegressionRunReq,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """执行基线核心回归池：run 记录挂在基线版本，用例可来自不同子版本。"""
    assert_project_access(db, user, project_id)
    baseline = _baseline_version_for_project(db, project_id)
    # 基线是跨版本的回归池。用例仍归属各自的子版本，本次执行清单则归入基线。
    stmt = select(TestCaseRow).where(
        TestCaseRow.project_id == project_id,
        TestCaseRow.baseline_regression.is_(True),
    )
    if body.case_ids:
        stmt = stmt.where(TestCaseRow.id.in_(list(dict.fromkeys(body.case_ids))))
    cases = list(db.scalars(stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all())
    if not cases:
        raise HTTPException(status_code=400, detail="请先从子版本加入已评审且脚本已验证的 P0 用例。")
    sel = select_executable_scripts(db, cases, preferred_kind="regression_api")
    missing_dicts = [i.to_dict() for i in sel.missing]
    stale_dicts = [i.to_dict() for i in sel.stale]
    readiness = _baseline_readiness(cases, sel)
    case_ids = [c.id for c in cases if readiness[c.id]["runnable"]]
    blocked_ids = {cid for cid, state in readiness.items() if not state["runnable"]}
    if not case_ids:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "所选用例均不可执行，请前往「测试用例」检查评审状态和脚本。",
                "missing_scripts": missing_dicts,
                "stale_scripts": stale_dicts,
            },
        )
    build_id = (body.build_id or "").strip()[:128]
    environment = (body.environment or "default").strip()[:64] or "default"
    ensure_execution_available(db, project_id, baseline.id, "regression", case_ids, build_id, environment)
    manifest, m_items = create_run_manifest(
        db,
        project_id=project_id,
        version_id=baseline.id,
        cases=cases,
        selection=sel,
        scope_type="baseline_regression",
        scope_level="partial" if body.case_ids else "full",
        build_id=build_id,
        environment=environment,
        created_by=user.username,
        is_baseline=True,
        preferred_kind="regression_api",
    )
    for mit in m_items:
        if mit.test_case_id in blocked_ids:
            mit.execution_status = "blocked"
            state = readiness[mit.test_case_id]
            reason_code = {
                "unapproved": "CASE_UNAPPROVED",
                "not_p0": "CASE_NOT_P0",
                "unverified": "SCRIPT_UNVERIFIED",
            }.get(state["status"])
            if reason_code:
                mit.reason_code = reason_code
                mit.reason_detail = state["reason"]
    refresh_manifest_summary(db, manifest, items=m_items)
    run = TestRunRow(
        project_id=project_id,
        version_id=baseline.id,
        manifest_id=manifest.id,
        build_id=build_id,
        environment=environment,
        kind="regression",
        scope={
            "case_ids": case_ids,
            "planned_case_ids": [c.id for c in cases],
            "baseline_regression": True,
            "require_verified": True,
            "manifest_id": manifest.id,
            "missing_scripts": missing_dicts,
            "stale_scripts": stale_dicts,
        },
        status="running",
        model=(body.model or "").strip(),
        triggered_by=user.username,
    )
    db.add(run)
    db.flush()
    task = AgentTaskRow(
        project_id=project_id,
        version_id=baseline.id,
        workflow="test_execution",
        model=(body.model or "").strip(),
        payload={
            "run_id": run.id,
            "case_ids": case_ids,
            "kind": "regression",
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
        "baseline_version_id": baseline.id,
        "status": task.status,
    }


# ---- 自动化脚本生成与手动编辑（均走断言守卫）
@router.get("/scripts/generating")
def list_generating_cases(
    project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[str]:
    assert_project_access(db, user, project_id)
    return generating_case_ids(db, project_id)


@router.post("/versions/{version_id}/scripts/generate")
def trigger_script_gen(
    project_id: str, version_id: str, body: ScriptGenReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    case_ids = list(dict.fromkeys(body.case_ids))
    cases = db.scalars(
        select(TestCaseRow).where(TestCaseRow.project_id == project_id, TestCaseRow.id.in_(case_ids))
    ).all()
    if len(cases) != len(case_ids):
        raise HTTPException(status_code=404, detail="部分测试用例不存在")
    if getattr(ver, "is_baseline", False):
        if any(not getattr(c, "baseline_regression", False) for c in cases):
            raise HTTPException(status_code=400, detail="请先将用例加入核心回归列表，再生成回归脚本。")
    elif any(c.version_id != ver.id for c in cases):
        raise HTTPException(status_code=400, detail="测试用例不属于当前子版本")
    if any(tc.status != "approved" for tc in cases):
        raise HTTPException(400, "所选用例中有未生效的用例，请先确认生效后再生成脚本")
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="script_generation",
        model=body.model or "", payload={**body.model_dump(), "case_ids": case_ids}, created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {"task_id": task.id, "status": task.status}


@router.put("/versions/{version_id}/test-cases/{case_id}/script")
def save_manual_script(
    project_id: str, version_id: str, case_id: str, body: ScriptManualIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    tc = db.get(TestCaseRow, case_id)
    if not tc or tc.project_id != project_id or not scope_contains(scope, tc.version_id):
        raise HTTPException(status_code=404, detail="测试用例不存在")
    if body.kind == "regression_api" and requires_browser(tc):
        raise HTTPException(422, "页面用例请保存为可执行的浏览器脚本")
    analysis = analyze_script(body.source_code, _case_to_test_point(tc))
    if not analysis.ok:
        raise HTTPException(status_code=422, detail={"message": "脚本未通过预期结果检查", "errors": analysis.errors})
    prev = db.scalar(
        select(TestScriptRow.version).where(TestScriptRow.test_case_id == tc.id)
        .order_by(TestScriptRow.version.desc()).limit(1)
    )
    row = TestScriptRow(
        test_case_id=tc.id, test_case_version=tc.version,
        expected_hash=effective_expected_hash(tc),
        script_hash=compute_script_hash(body.source_code),
        kind=body.kind, version=(prev or 0) + 1,
        filename=body.filename, source_code=body.source_code, assertions=[a.model_dump() for a in analysis.assertions],
        verification_status="unverified", verification_note="人工手动编辑保存，待执行验证",
        change_reason=body.change_reason,
        created_by={"user": user.username, "materials": filenames(by_case(db, [tc]).get(tc.id))},
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id,
        "version": row.version,
        "assertions": row.assertions,
        "verification_status": row.verification_status,
        "verification_note": row.verification_note,
    }
