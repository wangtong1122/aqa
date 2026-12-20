"""AI 自主探索接口：智能推荐章程、发起探索会话、实时步进回放与截图访问。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, scope_contains, version_scope
from aqa.coordination.dedup import ensure_task_available
from aqa.coordination.queue import enqueue_many
from aqa.db.session import get_session
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    DefectPatternRow,
    DefectRow,
    ExplorationSessionRow,
    ProjectAccountRow,
    RequirementRow,
    SurfaceContractRow,
    TestCaseRow,
    UserRow,
)
from aqa.store import exploration_directory

router = APIRouter(prefix="/projects/{project_id}/versions/{version_id}/explorations", tags=["AI Exploration"])

PERSONA_META = [
    {"id": "security_auditor", "label": "越权与权限检查员", "desc": "尝试直接访问受限页面、低权限按钮，检查是否越权或泄露敏感信息"},
    {"id": "boundary_breaker", "label": "表单边界挑刺员", "desc": "输入空值、超长字符、负数、特殊符号，测试重复点击与未保存退出"},
    {"id": "flow_walker", "label": "主流程体验员", "desc": "模拟真实用户走完核心业务流程、筛选分页、核对状态和数据库结果"},
    {"id": "ux_inspector", "label": "全站报错巡检员", "desc": "逐个点击菜单和页签，自动抓出白屏、页面报错、500 接口和卡顿"},
    {"id": "cross_surface", "label": "跨端联动测试员", "desc": "在多个端之间切换账号（如企管端→员工端），核对状态是否同步"},
]


class ExplorationCreateReq(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    charter: str = Field(min_length=4)
    persona: str = Field(default="security_auditor", pattern="^(security_auditor|boundary_breaker|flow_walker|ux_inspector|cross_surface)$")
    surface_code: str = "web"
    actor: str = ""
    requirement_id: str | None = None
    start_path: str = "/"
    max_steps: int = Field(default=45, ge=3, le=500)
    allow_destructive: bool = False
    model: str | None = None

    @field_validator("model", mode="before")
    @classmethod
    def _normalize_model(cls, v: Any) -> str | None:
        from aqa.common import normalize_optional_model

        return normalize_optional_model(v)


def _session_view(db: Session, row: ExplorationSessionRow, include_detail: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.id, "project_id": row.project_id, "version_id": row.version_id,
        "requirement_id": row.requirement_id, "title": row.title, "charter": row.charter,
        "persona": row.persona, "surface_code": row.surface_code, "actor": row.actor,
        "start_path": row.start_path, "max_steps": row.max_steps, "allow_destructive": row.allow_destructive,
        "status": row.status, "model": row.model, "task_id": row.task_id,
        "steps_executed": row.steps_executed, "pages_visited_count": len(row.pages_visited or []),
        "findings_count": len(row.defect_ids or []), "cases_proposed_count": len(row.test_case_ids or []),
        "summary": row.summary, "error": row.error, "created_by": row.created_by,
        "started_at": row.started_at.isoformat(),
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }
    if include_detail:
        defects = db.scalars(select(DefectRow).where(DefectRow.id.in_(row.defect_ids or []))).all() if row.defect_ids else []
        cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(row.test_case_ids or []))).all() if row.test_case_ids else []
        out["pages_visited"] = row.pages_visited or []
        out["step_logs"] = row.step_logs or []
        out["artifacts_meta"] = row.artifacts_meta or {}
        out["defects"] = [
            {"id": d.id, "code": d.code, "title": d.title, "severity": d.severity, "defect_type": d.defect_type, "status": d.status}
            for d in defects
        ]
        out["proposed_cases"] = [
            {"id": c.id, "code": c.code, "title": c.title, "priority": c.priority, "dimension": c.dimension, "status": c.status}
            for c in cases
        ]
    return out


@router.get("")
def list_explorations(
    project_id: str, version_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict[str, Any]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    stmt = select(ExplorationSessionRow).where(ExplorationSessionRow.project_id == project_id)
    if scope is not None:
        stmt = stmt.where(ExplorationSessionRow.version_id.in_(scope))
    rows = db.scalars(stmt.order_by(ExplorationSessionRow.started_at.desc())).all()
    return {"items": [_session_view(db, r) for r in rows], "personas": PERSONA_META}


@router.post("/suggest-charters")
def suggest_charters(
    project_id: str, version_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    """根据当前版本需求、启用业务规则、历史缺陷模式和多端契约，一键生成可执行探索章程建议。"""
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    ui_surfaces = [s for s in surfaces if s.kind in ("web", "h5", "miniapp")]
    default_surface = ui_surfaces[0].code if ui_surfaces else (surfaces[0].code if surfaces else "web")
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
    default_actor = accounts[0].alias if accounts else ""

    req_stmt = select(RequirementRow).where(RequirementRow.project_id == project_id)
    if scope is not None:
        req_stmt = req_stmt.where(RequirementRow.version_id.in_(scope))
    reqs = db.scalars(req_stmt).all()
    rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
    contracts = db.scalars(select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)).all()
    patterns = db.scalars(select(DefectPatternRow).where(DefectPatternRow.project_id == project_id)).all()

    suggestions: list[dict[str, Any]] = []
    # 1. 基于权限/安全业务规则
    sec_rules = [r for r in rules if r.category in ("permission", "security")]
    if sec_rules or accounts:
        rule_hint = "；".join(f"{r.title}（{r.content[:60]}）" for r in sec_rules[:3]) or "校验低权限/跨部门越权访问与敏感字段脱敏"
        low_actor = next((a.alias for a in accounts if "pm" in a.alias or "emp" in a.alias or "staff" in a.alias), default_actor)
        suggestions.append({
            "title": "权限越权与敏感数据可见性自主探索",
            "persona": "security_auditor",
            "surface_code": default_surface,
            "actor": low_actor,
            "start_path": "/",
            "max_steps": 35,
            "charter": f"以账号 {low_actor or '普通角色'} 自主巡检系统各页面与受限路由，重点验证：{rule_hint}；并切换高权限账号对比界面与返回数据差异。",
            "source": "业务规则中心",
        })

    # 2. 基于本版本需求
    for r in reqs[:2]:
        suggestions.append({
            "title": f"需求走查与表单边界探索：{r.title[:36]}",
            "persona": "boundary_breaker",
            "surface_code": default_surface,
            "actor": default_actor,
            "requirement_id": r.id,
            "start_path": "/",
            "max_steps": 30,
            "charter": f"围绕本版本需求「{r.title}」（{r.summary[:120]}）逛对应页面，测试主流程、必填/超长/负数边界提交、未保存关闭提示，并记录控制台报错或 500 接口。",
            "source": f"需求 {r.code}",
        })

    # 3. 基于多端契约
    if contracts:
        c = contracts[0]
        suggestions.append({
            "title": f"多端协同联动探索：{c.name}",
            "persona": "cross_surface",
            "surface_code": c.source_surface,
            "actor": default_actor,
            "start_path": "/",
            "max_steps": 40,
            "charter": f"先在 {c.source_surface} 端完成关键操作，再切换至 {c.target_surface} 端验证状态与数据是否实时同步（关联接口：{', '.join((c.shared_apis or [])[:4])}）。{c.description}",
            "source": "跨端联动关系",
        })

    # 4. 基于历史缺陷模式 / 通用全站巡检
    pat_hint = f"重点防复发历史错题：{patterns[0].title}（{patterns[0].symptom[:80]}）。" if patterns else ""
    suggestions.append({
        "title": "全站菜单与控制台报错自主巡检",
        "persona": "ux_inspector",
        "surface_code": default_surface,
        "actor": default_actor,
        "start_path": "/",
        "max_steps": 35,
        "charter": f"遍历 {default_surface} 端主要菜单和子页签，捕获白屏、JS 控制台报错、HTTP 4xx/5xx 接口异常及交互卡死问题。{pat_hint}",
        "source": "历史避坑库" if patterns else "通用巡检",
    })
    return suggestions


@router.post("")
def start_exploration(
    project_id: str, version_id: str, body: ExplorationCreateReq,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict[str, Any]:
    assert_project_access(db, user, project_id)
    assert_writable_version(db, project_id, version_id)

    task = AgentTaskRow(
        project_id=project_id, version_id=version_id, workflow="exploration",
        model=body.model or "", payload=body.model_dump(), created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    # 两次 flush 分别取得任务和会话 ID，补齐双向引用后再与队列记录一起提交，保证领取时能找到会话。
    db.flush()

    session = ExplorationSessionRow(
        project_id=project_id, version_id=version_id, requirement_id=body.requirement_id,
        title=body.title, charter=body.charter, persona=body.persona, surface_code=body.surface_code,
        actor=body.actor, start_path=body.start_path, max_steps=body.max_steps,
        allow_destructive=body.allow_destructive, status="running", model=body.model or "",
        task_id=task.id, created_by=user.username,
    )
    db.add(session)
    db.flush()
    task.payload = {**body.model_dump(), "session_id": session.id}
    enqueue_many(db, task)
    db.commit()
    return {"session_id": session.id, "task_id": task.id, "status": task.status}


@router.get("/{session_id}")
def get_exploration_detail(
    project_id: str, version_id: str, session_id: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
) -> dict[str, Any]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.get(ExplorationSessionRow, session_id)
    if not row or row.project_id != project_id or not scope_contains(scope, row.version_id):
        raise HTTPException(status_code=404, detail="探索会话不存在")
    return _session_view(db, row, include_detail=True)


@router.get("/{session_id}/screenshots/{filename}")
def get_screenshot(
    project_id: str, version_id: str, session_id: str, filename: str,
    user: UserRow = Depends(get_current_user), db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    _, scope = version_scope(db, project_id, version_id)
    row = db.get(ExplorationSessionRow, session_id)
    if not row or row.project_id != project_id or not scope_contains(scope, row.version_id):
        raise HTTPException(status_code=404, detail="探索会话不存在")
    # 基线视图下 session 可能属于任一子版本，必须用会话自身 version_id 拼截图路径
    base = exploration_directory(row)
    shot_path = (base / filename).resolve()
    if not shot_path.is_relative_to(base) or not shot_path.is_file():
        raise HTTPException(status_code=404, detail="截图不存在")
    return FileResponse(str(shot_path), media_type="image/png")


@router.delete("/{session_id}")
def delete_exploration(
    project_id: str, version_id: str, session_id: str,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict[str, str]:
    assert_project_access(db, user, project_id)
    _, scope = version_scope(db, project_id, version_id)
    row = db.get(ExplorationSessionRow, session_id)
    if row and row.project_id == project_id and scope_contains(scope, row.version_id):
        db.delete(row)
        db.commit()
    return {"deleted": session_id}
