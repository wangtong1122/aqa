"""版本维度需求文档管理：支持多格式文件（doc/docx/xlsx/md/csv/pdf/png/jpg/html）批量上传解析与自动提炼需求名称。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.config import RuntimeSettings, load_models
from aqa.db.session import get_session, storage_root
from aqa.db.tables import RequirementFileRow, RequirementRow, TestCaseRow, UserRow, VersionRow
from aqa.ingest.parser import parse_file, synthesize_requirement_summary
from aqa.secrets import sign_task_token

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


def _req_view(db: Session, r: RequirementRow, include_files: bool = False) -> dict[str, Any]:
    files = db.scalars(select(RequirementFileRow).where(RequirementFileRow.requirement_id == r.id)).all()
    cases = db.scalars(select(TestCaseRow).where(TestCaseRow.requirement_id == r.id)).all()
    out: dict[str, Any] = {
        "id": r.id, "code": r.code, "project_id": r.project_id, "version_id": r.version_id,
        "title": r.title, "summary": r.summary, "acceptance_criteria_md": r.acceptance_criteria_md,
        "repo_doc_paths": r.repo_doc_paths or [], "status": r.status, "created_by": r.created_by,
        "file_count": len(files), "case_count": len(cases),
        "approved_case_count": sum(1 for c in cases if c.status == "approved"),
        "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }
    if include_files:
        out["files"] = [_file_view(f) for f in files]
    return out


def _assert_version(db: Session, project_id: str, version_id: str) -> VersionRow:
    v = db.get(VersionRow, version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    return v


def _vision_params(project_id: str) -> tuple[str | None, str | None, str | None]:
    try:
        models = load_models()
        v_alias = models.routes.get("vision")
        if not v_alias or v_alias not in models.models:
            return None, None, None
        settings = RuntimeSettings()
        tok = sign_task_token(settings.task_token_secret, task_id="vision", project=project_id, workflow="ingest", model=v_alias) if settings.task_token_secret else None
        return settings.proxy_url, tok, v_alias
    except Exception:  # noqa: BLE001
        return None, None, None


@router.get("")
def list_requirements(project_id: str, version_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    _assert_version(db, project_id, version_id)
    rows = db.scalars(
        select(RequirementRow).where(RequirementRow.project_id == project_id, RequirementRow.version_id == version_id)
        .order_by(RequirementRow.created_at.desc())
    ).all()
    return [_req_view(db, r) for r in rows]


@router.post("")
def create_requirement(project_id: str, version_id: str, body: RequirementIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    _assert_version(db, project_id, version_id)
    count = len(db.scalars(select(RequirementRow.id).where(RequirementRow.version_id == version_id)).all())
    r = RequirementRow(
        project_id=project_id, version_id=version_id, code=f"REQ-{count + 1:03d}", created_by=user.username, **body.model_dump()
    )
    db.add(r)
    db.commit()
    return _req_view(db, r, include_files=True)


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
    _assert_version(db, project_id, version_id)
    dest_dir = storage_root() / project_id / version_id / "requirements"
    dest_dir.mkdir(parents=True, exist_ok=True)
    v_url, v_tok, v_model = _vision_params(project_id)

    count = len(db.scalars(select(RequirementRow.id).where(RequirementRow.version_id == version_id)).all())
    req = RequirementRow(
        project_id=project_id, version_id=version_id, code=f"REQ-{count + 1:03d}",
        title=title.strip() or "解析中…", created_by=user.username,
    )
    db.add(req)
    db.flush()

    filenames: list[str] = []
    parsed_docs: list[str] = []
    for uf in files:
        fname = uf.filename or f"file-{uuid.uuid4().hex[:6]}.txt"
        raw = await uf.read()
        saved = dest_dir / f"{uuid.uuid4().hex[:8]}_{fname}"
        saved.write_bytes(raw)
        pr = parse_file(saved, vision_endpoint=v_url, vision_token=v_tok, vision_model=v_model)
        db.add(
            RequirementFileRow(
                requirement_id=req.id, filename=fname, file_role=file_role, ext=saved.suffix.lower(),
                content_type=uf.content_type or "", storage_path=str(saved), size_bytes=len(raw),
                parsed_md=pr.markdown, parse_status=pr.status, parse_error=pr.error,
            )
        )
        filenames.append(fname)
        if pr.markdown:
            parsed_docs.append(pr.markdown)

    auto_title, auto_summary, auto_ac = synthesize_requirement_summary(filenames, parsed_docs)
    if not title.strip():
        req.title = auto_title
    req.summary = auto_summary
    req.acceptance_criteria_md = auto_ac
    db.commit()
    return _req_view(db, req, include_files=True)


@router.get("/{req_id}")
def get_requirement(project_id: str, version_id: str, req_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = db.get(RequirementRow, req_id)
    if not r or r.project_id != project_id or r.version_id != version_id:
        raise HTTPException(status_code=404, detail="需求不存在")
    return _req_view(db, r, include_files=True)


@router.put("/{req_id}")
def update_requirement(project_id: str, version_id: str, req_id: str, body: RequirementIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = db.get(RequirementRow, req_id)
    if not r or r.project_id != project_id or r.version_id != version_id:
        raise HTTPException(status_code=404, detail="需求不存在")
    for k, v in body.model_dump().items():
        setattr(r, k, v)
    db.commit()
    return _req_view(db, r, include_files=True)


@router.delete("/{req_id}")
def delete_requirement(project_id: str, version_id: str, req_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = db.get(RequirementRow, req_id)
    if r and r.project_id == project_id and r.version_id == version_id:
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
    r = db.get(RequirementRow, req_id)
    if not r or r.project_id != project_id or r.version_id != version_id:
        raise HTTPException(status_code=404, detail="需求不存在")
    dest_dir = storage_root() / project_id / version_id / "requirements"
    dest_dir.mkdir(parents=True, exist_ok=True)
    v_url, v_tok, v_model = _vision_params(project_id)
    added = []
    for uf in files:
        fname = uf.filename or f"file-{uuid.uuid4().hex[:6]}.txt"
        raw = await uf.read()
        saved = dest_dir / f"{uuid.uuid4().hex[:8]}_{fname}"
        saved.write_bytes(raw)
        pr = parse_file(saved, vision_endpoint=v_url, vision_token=v_tok, vision_model=v_model)
        frow = RequirementFileRow(
            requirement_id=r.id, filename=fname, file_role=file_role, ext=saved.suffix.lower(),
            content_type=uf.content_type or "", storage_path=str(saved), size_bytes=len(raw),
            parsed_md=pr.markdown, parse_status=pr.status, parse_error=pr.error,
        )
        db.add(frow)
        db.flush()
        added.append(_file_view(frow))
    db.commit()
    return {"added": added}


@router.post("/{req_id}/files/{file_id}/reparse")
def reparse_requirement_file(
    project_id: str, version_id: str, req_id: str, file_id: str,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """使用当前已配置的文档/识图模型重新解析已上传附件（原型图、PDF、Word 等）。"""
    assert_project_access(db, user, project_id)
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
    f = db.get(RequirementFileRow, file_id)
    if not f or f.requirement_id != req_id or not Path(f.storage_path).exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(f.storage_path, filename=f.filename)
