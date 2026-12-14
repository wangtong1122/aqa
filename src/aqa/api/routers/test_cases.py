"""测试用例管理（按版本）、自定义评审清单、AI 用例设计、AI 用例评审、评审落库（P0/P1 自动进回归池）、脚本生成与回归池管理。"""

from __future__ import annotations

import asyncio
import json
import math
import re
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.db.session import get_session, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    KnowledgeDocRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
    TestReviewRow,
    TestScriptRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import collect_project_repos
from aqa.guard.assertions import analyze_script
from aqa.ingest.legacy_cases import (
    LEGACY_CASE_EXTENSIONS,
    LegacyCasesParseReport,
    filter_legacy_report,
    parse_legacy_cases_files,
    render_legacy_cases_markdown,
)
from aqa.sandbox_driver import dispatch_task
from aqa.workflows_db import (
    _case_to_test_point,
    _next_code,
    expectation_hash,
    match_case_trace,
)

router = APIRouter(prefix="/projects/{project_id}", tags=["Test Cases & Review"])


class TestCaseIn(BaseModel):
    requirement_id: str | None = None
    title: str = Field(min_length=2, max_length=300)
    module: str = ""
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


class GenerateReq(BaseModel):
    requirement_id: str | None = None
    custom_prompt: str = ""
    dimensions: list[str] = Field(default_factory=lambda: ["functional", "ux", "unit", "security", "integration"])
    target: int = 15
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
    base_ref: str = "HEAD~1"
    changed_files: list[str] = Field(default_factory=list)
    include_p0: bool = True


def _case_view(db: Session, c: TestCaseRow) -> dict[str, Any]:
    latest_script = db.scalars(
        select(TestScriptRow).where(TestScriptRow.test_case_id == c.id).order_by(TestScriptRow.version.desc())
    ).first()
    return {
        "id": c.id, "code": c.code, "project_id": c.project_id, "version_id": c.version_id,
        "requirement_id": c.requirement_id, "title": c.title, "module": c.module, "dimension": c.dimension,
        "priority": c.priority, "kinds": c.kinds or [], "surfaces": c.surfaces or [], "actor": c.actor,
        "actors": c.actors or [], "preconditions": c.preconditions or [], "setup_steps": c.setup_steps or [],
        "steps": c.steps or [], "teardown_steps": c.teardown_steps or [], "expectations": c.expectations or [],
        "rule_ids": c.rule_ids or [], "trace": c.trace or {}, "rationale": c.rationale, "status": c.status,
        "in_regression": c.in_regression, "regression_kind": c.regression_kind, "version": c.version,
        "locked_hash": c.locked_hash, "review_feedback": c.review_feedback,
        "reviewed_by": c.reviewed_by, "reviewed_at": c.reviewed_at.isoformat() if c.reviewed_at else None,
        "latest_script": {
            "id": latest_script.id, "version": latest_script.version, "kind": latest_script.kind,
            "filename": latest_script.filename, "source_code": latest_script.source_code,
            "assertions": latest_script.assertions or [], "change_reason": latest_script.change_reason,
            "verification_status": getattr(latest_script, "verification_status", "passed") or "passed",
            "verification_note": getattr(latest_script, "verification_note", "") or "",
        } if latest_script else None,
        "created_at": c.created_at.isoformat(),
    }


# ---- 自定义评审规则与检查清单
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
@router.get("/versions/{version_id}/test-cases")
def list_test_cases(
    project_id: str, version_id: str, requirement_id: str | None = None,
    status: str | None = None, priority: str | None = None, dimension: str | None = None,
    in_regression: bool | None = None,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[dict]:
    assert_project_access(db, user, project_id)
    stmt = select(TestCaseRow).where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)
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
    rows = db.scalars(stmt.order_by(TestCaseRow.code)).all()
    return [_case_view(db, c) for c in rows]


@router.post("/versions/{version_id}/test-cases")
def create_test_case(
    project_id: str, version_id: str, body: TestCaseIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    proj = assert_project_access(db, user, project_id)
    code = _next_code(db, TestCaseRow, project_id, f"TP-{proj.code}")
    row = TestCaseRow(
        code=code, project_id=project_id, version_id=version_id, status="in_review",
        created_by={"workflow": "manual", "user": user.username}, **body.model_dump(),
    )
    db.add(row)
    db.commit()
    return _case_view(db, row)


@router.put("/versions/{version_id}/test-cases/{case_id}")
def update_test_case(
    project_id: str, version_id: str, case_id: str, body: TestCaseIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(TestCaseRow, case_id)
    if not row or row.project_id != project_id or row.version_id != version_id:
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
    return _case_view(db, row)


@router.delete("/versions/{version_id}/test-cases/{case_id}")
def delete_test_case(project_id: str, version_id: str, case_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(TestCaseRow, case_id)
    if row and row.project_id == project_id and row.version_id == version_id:
        db.delete(row)
        db.commit()
    return {"deleted": case_id}


# ---- AI 用例设计、AI 用例评审与人工关卡 ① 落库锁定（P0/P1 自动入回归）
@router.post("/versions/{version_id}/test-cases/generate")
def trigger_generate(
    project_id: str, version_id: str, body: GenerateReq, bg: BackgroundTasks,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req = db.get(RequirementRow, req_id)
        if not req or req.version_id != version_id:
            raise HTTPException(status_code=404, detail="需求不存在")
    payload = body.model_dump()
    payload["requirement_id"] = req_id
    payload["custom_prompt"] = (body.custom_prompt or "").strip()
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="case_design", status="running",
        model=body.model or "", payload=payload, created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {"task_id": task.id, "status": "running"}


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
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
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
    bg: BackgroundTasks,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """根据已预览解析的历史测试用例批次，触发 AI 智能体生成本平台标准测试用例。"""
    assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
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
        existing_reqs = db.scalars(
            select(RequirementRow).where(
                RequirementRow.project_id == project_id,
                RequirementRow.version_id == version_id,
            )
        ).all()
        by_code: dict[str, RequirementRow] = {
            r.code.strip().lower(): r for r in existing_reqs if (r.code or "").strip()
        }
        by_title: dict[str, RequirementRow] = {
            r.title.strip(): r for r in existing_reqs if (r.title or "").strip()
        }
        req_seq = len(existing_reqs)

        req_groups: dict[tuple[str, str], list[Any]] = {}
        for item in filtered.cases:
            rc, rt = _resolve_primary_requirement(item.req_code, item.req_title)
            if rc or rt:
                req_groups.setdefault((rc, rt), []).append(item)

        synced_by_req_id: dict[str, dict[str, Any]] = {}
        for (rc, rt), group_items in req_groups.items():
            matched_req = (by_code.get(rc.lower()) if rc else None) or (by_title.get(rt) if rt else None)
            created_flag = False
            if not matched_req:
                req_seq += 1
                new_code = rc[:48] if rc else f"REQ-{req_seq:03d}"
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
    task = AgentTaskRow(
        project_id=project_id,
        version_id=version_id,
        workflow="case_import",
        status="running",
        model=body.model or "",
        payload=task_payload,
        created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {
        "task_id": task.id,
        "status": "running",
        "batch_id": batch_id,
        "imported_count": n_cases,
        "target": resolved_target,
        "synced_requirements": synced_requirements,
    }


@router.post("/versions/{version_id}/test-cases/review")
def trigger_review(
    project_id: str, version_id: str, body: ReviewTriggerReq, bg: BackgroundTasks,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    ver = db.get(VersionRow, version_id)
    if not ver or ver.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    req_id = (body.requirement_id or "").strip() or None
    if req_id:
        req = db.get(RequirementRow, req_id)
        if not req or req.version_id != version_id:
            raise HTTPException(status_code=404, detail="需求不存在")
    payload = body.model_dump()
    payload["requirement_id"] = req_id
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="case_review", status="running",
        model=body.model or "", payload=payload, created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {"task_id": task.id, "status": "running"}


@router.get("/versions/{version_id}/reviews")
def list_reviews(
    project_id: str, version_id: str, requirement_id: str | None = None,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[dict]:
    assert_project_access(db, user, project_id)
    stmt = select(TestReviewRow).where(TestReviewRow.project_id == project_id, TestReviewRow.version_id == version_id)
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
    now = datetime.now(UTC)
    approved_codes: list[str] = []
    regression_added: list[str] = []
    for cid in body.case_ids:
        tc = db.get(TestCaseRow, cid)
        if not tc or tc.project_id != project_id or tc.version_id != version_id:
            continue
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
    """将上一版本的 P0/P1 回归用例及最新接口自动化脚本继承到当前版本。"""
    assert_project_access(db, user, project_id)
    if not db.get(VersionRow, version_id) or not db.get(VersionRow, body.from_version_id):
        raise HTTPException(status_code=404, detail="版本不存在")
    existing_codes = set(
        db.scalars(select(TestCaseRow.code).where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)).all()
    )
    prev_cases = db.scalars(
        select(TestCaseRow).where(
            TestCaseRow.project_id == project_id, TestCaseRow.version_id == body.from_version_id, TestCaseRow.in_regression.is_(True)
        )
    ).all()
    copied: list[str] = []
    for old in prev_cases:
        if old.code in existing_codes:
            continue
        new_tc = TestCaseRow(
            code=old.code, project_id=project_id, version_id=version_id, requirement_id=None,
            title=old.title, module=old.module, dimension=old.dimension, priority=old.priority,
            kinds=old.kinds, surfaces=old.surfaces, actor=old.actor, actors=old.actors,
            preconditions=old.preconditions, setup_steps=old.setup_steps, steps=old.steps,
            teardown_steps=old.teardown_steps, expectations=old.expectations, rule_ids=old.rule_ids,
            trace=old.trace or {},
            rationale=old.rationale, status="approved", in_regression=True, regression_kind=old.regression_kind,
            version=old.version, locked_hash=old.locked_hash, reviewed_by=old.reviewed_by, reviewed_at=old.reviewed_at,
            created_by={"inherited_from_version": body.from_version_id},
        )
        db.add(new_tc)
        db.flush()
        prev_script = db.scalars(
            select(TestScriptRow).where(TestScriptRow.test_case_id == old.id).order_by(TestScriptRow.version.desc())
        ).first()
        if prev_script:
            db.add(
                TestScriptRow(
                    test_case_id=new_tc.id, test_case_version=new_tc.version, kind=prev_script.kind, version=1,
                    filename=prev_script.filename, source_code=prev_script.source_code, assertions=prev_script.assertions,
                    verification_status=getattr(prev_script, "verification_status", "passed") or "passed",
                    verification_note=getattr(prev_script, "verification_note", "") or "",
                    change_reason=f"继承自版本 {body.from_version_id}", created_by={"user": user.username},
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
    tc = db.get(TestCaseRow, case_id)
    if not tc or tc.project_id != project_id or tc.version_id != version_id:
        raise HTTPException(status_code=404, detail="测试用例不存在")
    tc.in_regression = body.in_regression
    if body.regression_kind:
        tc.regression_kind = body.regression_kind
    db.commit()
    return _case_view(db, tc)


@router.post("/versions/{version_id}/regression/select-by-diff")
def select_regression_by_diff(
    project_id: str, version_id: str, body: SelectByDiffReq,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict[str, Any]:
    """根据关联代码仓库的近期改动文件（或手动粘贴的改动文件清单）智能圈选受影响的回归用例 + P0 核心必跑用例。"""
    assert_project_access(db, user, project_id)
    repo_entries = collect_project_repos(db, project_id)
    changed_files: list[str] = [f.strip() for f in body.changed_files if f.strip()]
    changed_surfaces: set[str] = set()
    repo_notes: list[str] = []

    if not changed_files:
        for repo in repo_entries:
            if not repo["local_path"]:
                continue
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

    reg_cases = db.scalars(
        select(TestCaseRow).where(
            TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id, TestCaseRow.in_regression.is_(True)
        ).order_by(TestCaseRow.priority, TestCaseRow.code)
    ).all()
    rules = {r.id: r for r in db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)).all()}

    stop_words = {"src", "app", "api", "web", "views", "pages", "index", "main", "test", "tests", "com", "java", "py", "ts", "tsx", "vue", "js", "json", "md", "yaml", "yml"}
    tokens = {
        seg.lower()
        for f in changed_files
        for seg in re.split(r"[:/\\._-]+", f)
        if len(seg) >= 2 and seg.lower() not in stop_words
    }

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

        has_trace_hit = False
        if trace_hits["code_refs"]:
            has_trace_hit = True
            reasons.append(f"命中源码溯源 trace：{', '.join(trace_hits['code_refs'][:4])}")
        if trace_hits["api_endpoints"]:
            has_trace_hit = True
            reasons.append(f"命中接口溯源 trace：{', '.join(trace_hits['api_endpoints'][:4])}")
        if trace_hits["db_tables"]:
            has_trace_hit = True
            reasons.append(f"命中库表溯源 trace：{', '.join(trace_hits['db_tables'][:4])}")

        if body.include_p0 and tc.priority == "P0":
            reasons.append("P0 核心必跑")
        hit_surfaces = [sc for sc in (tc.surfaces or []) if sc in changed_surfaces]
        if hit_surfaces:
            reasons.append(f"涉及改动端：{', '.join(hit_surfaces)}")

        # 仅在未命中精确 trace 时回退至关键词匹配
        if not has_trace_hit:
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
        "changed_files": changed_files,
        "matched_case_ids": matched_ids,
        "items": items,
        "total_regression": len(reg_cases),
        "repo_notes": repo_notes,
    }


# ---- 自动化脚本生成与手动编辑（均走断言守卫）
@router.post("/versions/{version_id}/scripts/generate")
def trigger_script_gen(
    project_id: str, version_id: str, body: ScriptGenReq, bg: BackgroundTasks,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="script_generation", status="running",
        model=body.model or "", payload=body.model_dump(), created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {"task_id": task.id, "status": "running"}


@router.put("/versions/{version_id}/test-cases/{case_id}/script")
def save_manual_script(
    project_id: str, version_id: str, case_id: str, body: ScriptManualIn,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    tc = db.get(TestCaseRow, case_id)
    if not tc or tc.project_id != project_id or tc.version_id != version_id:
        raise HTTPException(status_code=404, detail="测试用例不存在")
    analysis = analyze_script(body.source_code, _case_to_test_point(tc))
    if not analysis.ok:
        raise HTTPException(status_code=422, detail={"message": "断言守卫未通过", "errors": analysis.errors})
    prev = db.scalars(select(TestScriptRow.version).where(TestScriptRow.test_case_id == tc.id).order_by(TestScriptRow.version.desc())).first()
    row = TestScriptRow(
        test_case_id=tc.id, test_case_version=tc.version, kind=body.kind, version=(prev or 0) + 1,
        filename=body.filename, source_code=body.source_code, assertions=[a.model_dump() for a in analysis.assertions],
        verification_status="unverified", verification_note="人工手动编辑保存，待执行验证",
        change_reason=body.change_reason, created_by={"user": user.username},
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
