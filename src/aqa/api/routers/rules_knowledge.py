"""业务规则中心（手动新增/编辑/变更联动用例复审）与项目知识库（历史多格式导入 + 扫描本地代码库）。"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.config import RuntimeSettings, load_models
from aqa.db.session import get_session, storage_root
from aqa.db.tables import AgentTaskRow, BusinessRuleRow, KnowledgeDocRow, TestCaseRow, UserRow
from aqa.ingest.parser import parse_file
from aqa.sandbox_driver import dispatch_task
from aqa.secrets import sign_task_token

router = APIRouter(prefix="/projects/{project_id}", tags=["Rules & Knowledge"])


class RuleIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    module: str = ""
    surface_code: str = ""
    category: str = "business"
    content: str = Field(min_length=2)
    trace: dict[str, Any] = Field(default_factory=dict)
    status: str = Field(default="active", pattern="^(active|disabled)$")


class KnowledgeIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    category: str = "domain"
    content_md: str = ""


class ColdStartReq(BaseModel):
    knowledge_doc_ids: list[str] = Field(default_factory=list)
    scan_repos: bool = True
    model: str | None = None


def _rule_view(r: BusinessRuleRow) -> dict[str, Any]:
    return {
        "id": r.id, "code": r.code, "title": r.title, "module": r.module, "surface_code": r.surface_code,
        "category": r.category, "content": r.content, "trace": r.trace or {}, "status": r.status,
        "source": r.source, "version": r.version, "updated_by": r.updated_by,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def _kd_view(k: KnowledgeDocRow) -> dict[str, Any]:
    return {
        "id": k.id, "title": k.title, "category": k.category, "content_md": k.content_md,
        "source_file": k.source_file, "updated_by": k.updated_by,
        "updated_at": k.updated_at.isoformat() if k.updated_at else None,
    }


def _next_rule_code(db: Session, project_id: str) -> str:
    codes = db.scalars(select(BusinessRuleRow.code).where(BusinessRuleRow.project_id == project_id)).all()
    nums = [int(m.group(1)) for c in codes if (m := re.search(r"(\d+)$", c))]
    return f"BR-{(max(nums) if nums else 0) + 1:04d}"


@router.get("/rules")
def list_rules(project_id: str, category: str | None = None, status: str | None = None,
               user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    stmt = select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)
    if category:
        stmt = stmt.where(BusinessRuleRow.category == category)
    if status:
        stmt = stmt.where(BusinessRuleRow.status == status)
    return [_rule_view(r) for r in db.scalars(stmt.order_by(BusinessRuleRow.code)).all()]


@router.post("/rules")
def create_rule(project_id: str, body: RuleIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = BusinessRuleRow(
        project_id=project_id, code=_next_rule_code(db, project_id), source="manual", updated_by=user.username, **body.model_dump()
    )
    db.add(row)
    db.commit()
    return _rule_view(row)


@router.put("/rules/{rule_id}")
def update_rule(project_id: str, rule_id: str, body: RuleIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    """编辑业务规则：自动递增版本，并把关联该规则的已锁定用例标记为 rule_changed（待复审）。"""
    assert_project_access(db, user, project_id)
    row = db.get(BusinessRuleRow, rule_id)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="业务规则不存在")
    content_changed = row.content != body.content or row.status != body.status
    for k, v in body.model_dump().items():
        setattr(row, k, v)
    row.version += 1
    row.updated_by = user.username

    impacted_cases: list[str] = []
    if content_changed:
        cases = db.scalars(select(TestCaseRow).where(TestCaseRow.project_id == project_id, TestCaseRow.status == "approved")).all()
        for tc in cases:
            if rule_id in (tc.rule_ids or []):
                tc.status = "rule_changed"
                impacted_cases.append(tc.code)
    db.commit()
    return {**_rule_view(row), "impacted_test_cases": impacted_cases}


@router.delete("/rules/{rule_id}")
def delete_rule(project_id: str, rule_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(BusinessRuleRow, rule_id)
    if row and row.project_id == project_id:
        db.delete(row)
        db.commit()
    return {"deleted": rule_id}


# ---- 项目知识库 & 历史多格式资产导入
@router.get("/knowledge")
def list_knowledge(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    rows = db.scalars(select(KnowledgeDocRow).where(KnowledgeDocRow.project_id == project_id).order_by(KnowledgeDocRow.updated_at.desc())).all()
    return [_kd_view(k) for k in rows]


@router.post("/knowledge")
def create_knowledge(project_id: str, body: KnowledgeIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = KnowledgeDocRow(project_id=project_id, updated_by=user.username, **body.model_dump())
    db.add(row)
    db.commit()
    return _kd_view(row)


@router.put("/knowledge/{doc_id}")
def update_knowledge(project_id: str, doc_id: str, body: KnowledgeIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(KnowledgeDocRow, doc_id)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="知识库文档不存在")
    row.title = body.title
    row.category = body.category
    row.content_md = body.content_md
    row.updated_by = user.username
    db.commit()
    return _kd_view(row)


@router.delete("/knowledge/{doc_id}")
def delete_knowledge(project_id: str, doc_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(KnowledgeDocRow, doc_id)
    if row and row.project_id == project_id:
        db.delete(row)
        db.commit()
    return {"deleted": doc_id}


def _vision_params(project_id: str) -> tuple[str | None, str | None, str | None]:
    try:
        models = load_models()
        v_alias = models.routes.get("vision")
        if not v_alias or v_alias not in models.models:
            return None, None, None
        settings = RuntimeSettings()
        tok = (
            sign_task_token(settings.task_token_secret, task_id="vision", project=project_id, workflow="ingest", model=v_alias)
            if settings.task_token_secret
            else None
        )
        return settings.proxy_url, tok, v_alias
    except Exception:  # noqa: BLE001
        return None, None, None


@router.post("/knowledge/import-files")
async def import_history_files(
    project_id: str,
    category: str = Form("history_req"),
    files: list[UploadFile] = File(...),
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict:
    """批量导入历史需求、原型图、设计文档、历史用例、历史缺陷清单，自动解析为知识库文档。"""
    assert_project_access(db, user, project_id)
    dest_dir = storage_root() / project_id / "knowledge"
    dest_dir.mkdir(parents=True, exist_ok=True)
    v_url, v_tok, v_model = _vision_params(project_id)
    imported = []
    for uf in files:
        fname = uf.filename or f"upload-{uuid.uuid4().hex[:6]}.txt"
        saved = dest_dir / f"{uuid.uuid4().hex[:8]}_{fname}"
        saved.write_bytes(await uf.read())
        parsed = parse_file(saved, vision_endpoint=v_url, vision_token=v_tok, vision_model=v_model)
        row = KnowledgeDocRow(
            project_id=project_id, title=fname, category=category,
            content_md=parsed.markdown or f"解析失败：{parsed.error}",
            source_file=str(saved), updated_by=user.username,
        )
        db.add(row)
        db.flush()
        imported.append({**_kd_view(row), "parse_status": parsed.status, "parse_error": parsed.error})
    db.commit()
    return {"imported": imported}


@router.post("/knowledge/cold-start")
def trigger_cold_start(
    project_id: str, body: ColdStartReq, bg: BackgroundTasks,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """触发业务规则提炼：扫描项目多仓代码 + 结合已导入历史资产沉淀知识库与业务规则。"""
    assert_project_access(db, user, project_id)
    task = AgentTaskRow(
        project_id=project_id, workflow="rule_extraction", status="running", model=body.model or "",
        payload=body.model_dump(), created_by=user.username,
    )
    db.add(task)
    db.commit()
    bg.add_task(asyncio.run, dispatch_task(task.id))
    return {"task_id": task.id, "status": "running"}
