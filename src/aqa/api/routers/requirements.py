"""版本维度需求文档管理：支持多格式文件（doc/docx/xlsx/md/csv/pdf/png/jpg/html）批量上传解析与自动提炼需求名称。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, scope_contains, version_scope
from aqa.common import clip_str, resolve_vision_route, safe_upload_filename
from aqa.db.session import get_session, storage_root
from aqa.db.tables import RequirementFileRow, RequirementRow, TestCaseRow, UserRow
from aqa.db.utils import next_requirement_code
from aqa.ingest.parser import parse_file, synthesize_requirement_summary

router = APIRouter(prefix="/projects/{project_id}/versions/{version_id}/requirements", tags=["Requirements"])


class RequirementIn(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    summary: str = ""
    acceptance_criteria_md: str = ""
    repo_doc_paths: list[str] = Field(default_factory=list)
    status: str = Field(default="active", pattern="^(draft|active|archived)$")


def _file_view(f: RequirementFileRow) -> dict[str, Any]:
    return {
        "id": f.id, "filename": f.filename, "file_role": f.file_role, "ext": f.ext,
        "size_bytes": f.size_bytes, "parse_status": f.parse_status, "parse_error": f.parse_error,
        "parsed_md": f.parsed_md, "created_at": f.created_at.isoformat(),
    }


def _req_view(r: RequirementRow, file_count: int, case_count: int, approved: int) -> dict[str, Any]:
    return {
        "id": r.id, "code": r.code, "project_id": r.project_id, "version_id": r.version_id,
        "title": r.title, "summary": r.summary, "acceptance_criteria_md": r.acceptance_criteria_md,
        "repo_doc_paths": r.repo_doc_paths or [], "status": r.status, "created_by": r.created_by,
        "file_count": file_count, "case_count": case_count, "approved_case_count": approved,
        "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def _detail(db: Session, r: RequirementRow) -> dict[str, Any]:
    files = db.scalars(select(RequirementFileRow).where(RequirementFileRow.requirement_id == r.id)).all()
    count, approved = db.execute(
        select(func.count(), func.count(case((TestCaseRow.status == "approved", 1))))
        .where(TestCaseRow.requirement_id == r.id)
    ).one()
    return {**_req_view(r, len(files), count, approved), "files": [_file_view(f) for f in files]}


def _requirement(db: Session, project_id: str, version_id: str, req_id: str, *, write: bool = False) -> RequirementRow:
    if write:
        assert_writable_version(db, project_id, version_id)
        scope = [version_id]
    else:
        _, scope = version_scope(db, project_id, version_id)
    row = db.get(RequirementRow, req_id)
    if not row or row.project_id != project_id or not scope_contains(scope, row.version_id):
        raise HTTPException(status_code=404, detail="当前版本中没有这条需求")
    return row


_vision_params = resolve_vision_route


@router.get("")
def list_requirements(project_id: str, version_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    # 只取数量，避免为每行分别加载所有附件正文、脚本步骤和预期结果。
    file_count = select(func.count()).where(RequirementFileRow.requirement_id == RequirementRow.id)
    case_count = select(func.count()).where(TestCaseRow.requirement_id == RequirementRow.id)
    approved = case_count.where(TestCaseRow.status == "approved")
    stmt = select(
        RequirementRow, file_count.scalar_subquery(), case_count.scalar_subquery(), approved.scalar_subquery()
    ).where(RequirementRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(RequirementRow.version_id.in_(scope))
    rows = db.execute(stmt.order_by(RequirementRow.created_at.desc()))
    return [_req_view(*row) for row in rows]


@router.post("")
def create_requirement(project_id: str, version_id: str, body: RequirementIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    r = RequirementRow(
        project_id=project_id, version_id=version_id, code=next_requirement_code(db, version_id), created_by=user.username, **body.model_dump()
    )
    db.add(r)
    db.commit()
    return _detail(db, r)


@router.post("/import")
async def create_requirement_from_files(
    project_id: str,
    version_id: str,
    title: str = Form(""),
    file_role: str = Form("prd"),
    files: list[UploadFile] = File(...),
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict:
    """多文件上传（需求文档+原型图+设计文档）并自动解析生成需求名称、概要与验收要点。"""
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)
    parsed = await _parse_files(project_id, version_id, files, file_role)
    auto_title, summary, criteria = synthesize_requirement_summary(
        [f.filename for f in parsed], [f.parsed_md for f in parsed if f.parsed_md]
    )
    req = RequirementRow(
        project_id=project_id, version_id=version_id, code=next_requirement_code(db, version_id),
        title=clip_str(title.strip() or auto_title, 256, default="未命名需求"),
        summary=summary, acceptance_criteria_md=criteria, created_by=user.username,
    )
    db.add(req)
    db.flush()
    for file in parsed:
        file.requirement_id = req.id
    db.add_all(parsed)
    db.commit()
    return _detail(db, req)


@router.get("/{req_id}")
def get_requirement(project_id: str, version_id: str, req_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = _requirement(db, project_id, version_id, req_id)
    return _detail(db, r)


@router.put("/{req_id}")
def update_requirement(project_id: str, version_id: str, req_id: str, body: RequirementIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = _requirement(db, project_id, version_id, req_id, write=True)
    for k, v in body.model_dump().items():
        setattr(r, k, v)
    db.commit()
    return _detail(db, r)


@router.delete("/{req_id}")
def delete_requirement(project_id: str, version_id: str, req_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = _requirement(db, project_id, version_id, req_id, write=True)
    db.delete(r)
    db.commit()
    return {"deleted": req_id}


@router.post("/{req_id}/files")
async def upload_requirement_files(
    project_id: str, version_id: str, req_id: str,
    file_role: str = Form("prd"),
    files: list[UploadFile] = File(...),
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    _requirement(db, project_id, version_id, req_id, write=True)
    parsed = await _parse_files(project_id, version_id, files, file_role)
    for file in parsed:
        file.requirement_id = req_id
    db.add_all(parsed)
    db.commit()
    return {"added": [_file_view(file) for file in parsed]}


async def _parse_files(
    project_id: str, version_id: str, files: list[UploadFile], file_role: str
) -> list[RequirementFileRow]:
    dest_dir = storage_root() / project_id / version_id / "requirements"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 识图会同步调用本进程的 /proxy，解析期间必须让出事件循环。
    v_url, v_tok, v_model = await run_in_threadpool(_vision_params, project_id)
    added = []
    for uf in files:
        fname = safe_upload_filename(uf.filename, fallback=f"file-{uuid.uuid4().hex[:6]}.txt")
        raw = await uf.read()
        # 原始文件名供展示，存储路径单独加前缀，避免同名附件相互覆盖或影响历史文件重解析。
        saved = dest_dir / f"{uuid.uuid4().hex[:8]}_{fname}"
        saved.write_bytes(raw)
        pr = await run_in_threadpool(
            parse_file, saved, vision_endpoint=v_url, vision_token=v_tok, vision_model=v_model
        )
        frow = RequirementFileRow(
            filename=clip_str(fname, 256), file_role=clip_str(file_role, 32, default="prd"),
            ext=clip_str(saved.suffix.lower(), 16), content_type=clip_str(uf.content_type, 128),
            storage_path=clip_str(saved, 512), size_bytes=len(raw),
            parsed_md=pr.markdown, parse_status=pr.status, parse_error=pr.error,
        )
        added.append(frow)
    return added


@router.post("/{req_id}/files/{file_id}/reparse")
def reparse_requirement_file(
    project_id: str, version_id: str, req_id: str, file_id: str,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """使用当前已配置的文档/识图模型重新解析已上传附件（原型图、PDF、Word 等）。"""
    assert_project_access(db, user, project_id)
    _requirement(db, project_id, version_id, req_id, write=True)
    f = db.get(RequirementFileRow, file_id)
    if not f or f.requirement_id != req_id or not Path(f.storage_path).exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    v_url, v_tok, v_model = _vision_params(project_id)
    pr = parse_file(Path(f.storage_path), vision_endpoint=v_url, vision_token=v_tok, vision_model=v_model)
    f.parsed_md = pr.markdown
    f.parse_status = pr.status
    f.parse_error = pr.error
    db.commit()
    return _file_view(f)


@router.get("/{req_id}/files/{file_id}/download")
def download_requirement_file(
    project_id: str, version_id: str, req_id: str, file_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    _requirement(db, project_id, version_id, req_id)
    f = db.get(RequirementFileRow, file_id)
    if not f or f.requirement_id != req_id or not Path(f.storage_path).exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(f.storage_path, filename=f.filename)
