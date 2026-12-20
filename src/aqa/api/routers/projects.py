"""项目管理、多端多仓配置、多账号（4 种认证策略）、只读库、端间契约与版本目录 CRUD。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from aqa.api.deps import (
    assert_project_access,
    encrypt_creds_dict,
    get_current_user,
    mask_creds_dict,
    maybe_encrypt,
    require_qa,
)
from aqa.api.version_scope import BASELINE_NAME, assert_writable_version, ensure_project_baseline
from aqa.common import clip_str, normalize_optional_model
from aqa.config import ProjectCode, ProjectId
from aqa.context import ProjectContextHub
from aqa.coordination.queue import enqueue_many
from aqa.db.session import get_session
from aqa.db.sources import delete_with_snapshots
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectMemberRow,
    ProjectRepoRow,
    ProjectRow,
    RequirementRow,
    SourceSnapshotRow,
    SurfaceContractRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import collect_project_repos, normalize_local_path
from aqa.quality_gates import preview_execution_scope, resolve_scope_requirements
from aqa.runtime.db import ReadonlyDB
from aqa.workflows import db_to_project_config

router = APIRouter(prefix="/projects", tags=["Projects"])


class ProjectIn(BaseModel):
    id: ProjectId
    code: ProjectCode
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    data_prefix: str = "[AQA-TEST]"
    default_auth: dict[str, Any] = Field(default_factory=lambda: {"strategy": "ai_auto", "options": {}})
    default_headers: dict[str, str] = Field(default_factory=dict)
    allowed_hosts: list[str] = Field(default_factory=list)
    timeout_s: float = 20.0
    auto_confirm_repro_defect: bool = False
    record_video_on_failure: bool = True


class ProjectPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    data_prefix: str | None = None
    default_auth: dict[str, Any] | None = None
    default_headers: dict[str, str] | None = None
    allowed_hosts: list[str] | None = None
    timeout_s: float | None = None
    auto_confirm_repro_defect: bool | None = None
    record_video_on_failure: bool | None = None


class SurfaceIn(BaseModel):
    code: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_\-]{1,40}$")
    name: str
    kind: str = Field(default="web", pattern="^(web|h5|api|miniapp)$")
    base_url: str = ""
    repo_name: str = ""
    repo_path: str = ""
    repo_git_url: str = ""
    repo_branch: str = "main"
    docs_dir: str = "docs"
    default_auth: dict[str, Any] | None = None


class AccountIn(BaseModel):
    alias: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_\-]{1,40}$")
    role: str = "USER"
    surface_code: str = ""
    description: str = ""
    auth_override: dict[str, Any] | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, str] = Field(default_factory=dict)


class RepoIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    repo_type: str = Field(default="backend", pattern="^(backend|frontend|fullstack|docs|other)$")
    local_path: str = ""
    git_url: str = ""
    branch: str = "main"
    docs_dir: str = "docs"
    surface_code: str = ""
    description: str = ""


class DatabaseIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    db_type: str = Field(default="mysql", pattern="^mysql$")
    host: str = Field(default="", max_length=256)
    port: int = Field(default=3306, ge=1, le=65535)
    database: str = Field(default="", max_length=128)
    username: str = Field(default="", max_length=128)
    password: str = ""
    dsn: str = ""
    dsn_env: str = Field(default="", max_length=128)
    description: str = ""
    max_rows: int = 200


class ContractIn(BaseModel):
    name: str
    source_surface: str
    target_surface: str
    shared_apis: list[str] = Field(default_factory=list)
    shared_tables: list[str] = Field(default_factory=list)
    description: str = ""


class VersionIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    status: str = Field(default="active", pattern="^(active|released|archived)$")


class ContextRefreshReq(BaseModel):
    version_id: str | None = None
    db_names: list[str] | None = None
    refresh_code_map: bool = True


class AutopilotTriggerReq(BaseModel):
    version_id: str | None = None
    requirement_ids: list[str] = Field(default_factory=list)
    include_regression: bool = False
    build_id: str = ""
    environment: str = "default"
    dimensions: list[str] = Field(default_factory=lambda: ["functional", "ux", "unit", "security", "integration"])
    # 0 表示不设固定条数，由需求/模块复杂度自动决定
    target_cases: int = Field(default=0, ge=0, le=300)
    max_shards: int = Field(default=6, ge=1, le=20)
    custom_prompt: str = ""
    script_kind: str = Field(default="executable", pattern="^(executable|regression_api)$")
    run_rule_extraction: bool = True
    run_case_review: bool = True
    defer_review: bool = False
    run_script_and_execute: bool = True
    run_exploration: bool = True
    exploration_personas: list[str] = Field(
        default_factory=lambda: ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]
    )
    exploration_max_steps: int = Field(default=45, ge=5, le=500)
    exploration_max_sessions: int = Field(default=10, ge=1, le=30)
    enable_area_exploration: bool = True
    exploration_concurrency: int | None = Field(default=None, ge=1, le=4)
    deep_mode: bool = False
    include_a11y_audit: bool = False
    generate_report: bool = True
    force_refresh_context: bool = False
    req_concurrency: int = Field(default=2, ge=1, le=4)
    budget_minutes: int | None = Field(default=None, ge=1, le=240)
    run_smoke_first: bool = True
    model: str | None = None
    force: bool = False

    @field_validator("model", mode="before")
    @classmethod
    def _normalize_model(cls, v: Any) -> str | None:
        return normalize_optional_model(v)


def _format_project_summary(
    p: ProjectRow,
    *,
    surface_count: int,
    repo_count: int,
    account_count: int,
    database_count: int,
    version_count: int,
    latest: VersionRow | None,
) -> dict[str, Any]:
    return {
        "id": p.id, "code": p.code, "name": p.name, "description": p.description,
        "data_prefix": p.data_prefix, "default_auth": p.default_auth, "default_headers": p.default_headers,
        "allowed_hosts": p.allowed_hosts, "timeout_s": p.timeout_s,
        "auto_confirm_repro_defect": p.auto_confirm_repro_defect,
        "record_video_on_failure": bool(getattr(p, "record_video_on_failure", True)),
        "surface_count": surface_count, "repo_count": repo_count, "account_count": account_count,
        "database_count": database_count, "version_count": version_count,
        "latest_version": {"id": latest.id, "name": latest.name} if latest else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def _summary_query():
    # 按 project_id 索引分别计数，避免多张一对多表同时连接造成行数相乘。
    def count_rows(model):
        return (
            select(func.count()).where(model.project_id == ProjectRow.id)
            .correlate(ProjectRow).scalar_subquery()
        )

    # 子版本优先；仅在没有子版本时回退到基线。
    latest_id = (
        select(VersionRow.id)
        .where(VersionRow.project_id == ProjectRow.id)
        .order_by(VersionRow.is_baseline.asc(), VersionRow.created_at.desc())
        .limit(1)
        .correlate(ProjectRow)
        .scalar_subquery()
    )
    return (
        select(
            ProjectRow, VersionRow,
            count_rows(AppSurfaceRow).label("surface_count"),
            count_rows(ProjectRepoRow).label("repo_count"),
            count_rows(ProjectAccountRow).label("account_count"),
            count_rows(ProjectDatabaseRow).label("database_count"),
            count_rows(VersionRow).label("version_count"),
        )
        .outerjoin(VersionRow, VersionRow.id == latest_id)
        .options(load_only(VersionRow.id, VersionRow.name, raiseload=True))
    )


def _repo_view(r: ProjectRepoRow) -> dict[str, Any]:
    return {
        "id": r.id, "name": r.name, "repo_type": r.repo_type, "local_path": r.local_path,
        "git_url": r.git_url, "branch": r.branch, "docs_dir": r.docs_dir,
        "surface_code": r.surface_code, "description": r.description,
    }


def _surface_view(s: AppSurfaceRow) -> dict[str, Any]:
    return {
        "id": s.id, "code": s.code, "name": s.name, "kind": s.kind, "base_url": s.base_url,
        "repo_name": s.repo_name, "repo_path": s.repo_path, "repo_git_url": s.repo_git_url,
        "repo_branch": s.repo_branch, "docs_dir": s.docs_dir, "default_auth": s.default_auth,
    }


def _account_view(a: ProjectAccountRow) -> dict[str, Any]:
    return {
        "id": a.id, "alias": a.alias, "role": a.role, "surface_code": a.surface_code,
        "description": a.description, "auth_override": a.auth_override,
        "attributes": a.attributes or {}, "credentials_masked": mask_creds_dict(a.credentials_encrypted),
    }


def _db_view(d: ProjectDatabaseRow) -> dict[str, Any]:
    return {
        "id": d.id,
        "name": d.name,
        "db_type": d.db_type or "mysql",
        "host": d.host or "",
        "port": d.port or 3306,
        "database": d.database or "",
        "username": d.username or "",
        "has_password": bool(d.password_encrypted),
        "dsn_env": d.dsn_env,
        "has_dsn": bool(d.dsn_encrypted),
        "description": d.description,
        "max_rows": d.max_rows,
    }


def _contract_view(c: SurfaceContractRow) -> dict[str, Any]:
    return {
        "id": c.id, "name": c.name, "source_surface": c.source_surface, "target_surface": c.target_surface,
        "shared_apis": c.shared_apis or [], "shared_tables": c.shared_tables or [], "description": c.description,
    }


def _version_view(v: VersionRow) -> dict[str, Any]:
    return {"id": v.id, "project_id": v.project_id, "name": v.name, "description": v.description,
            "status": v.status, "is_baseline": bool(getattr(v, "is_baseline", False)),
            "created_at": v.created_at.isoformat()}


@router.get("")
def list_projects(user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    stmt = _summary_query()
    if user.role == "admin":
        stmt = stmt.order_by(ProjectRow.created_at)
    else:
        memberships = select(ProjectMemberRow.project_id).where(ProjectMemberRow.user_id == user.id)
        stmt = stmt.where(ProjectRow.id.in_(memberships))
    return [
        _format_project_summary(
            row.ProjectRow, latest=row.VersionRow, surface_count=row.surface_count,
            repo_count=row.repo_count, account_count=row.account_count,
            database_count=row.database_count, version_count=row.version_count,
        )
        for row in db.execute(stmt)
    ]


@router.post("")
def create_project(body: ProjectIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    if db.get(ProjectRow, body.id):
        raise HTTPException(status_code=409, detail=f"项目 ID {body.id} 已存在")
    if db.scalar(select(ProjectRow).where(ProjectRow.code == body.code)):
        raise HTTPException(status_code=409, detail=f"项目编码 {body.code} 已存在")
    p = ProjectRow(**body.model_dump())
    db.add(p)
    db.flush()
    db.add(ProjectMemberRow(project_id=p.id, user_id=user.id, role="owner"))
    # 每个项目创建时自动生成基线版本；子版本由用户在版本目录手动新建
    baseline = ensure_project_baseline(db, p.id)
    db.commit()
    return _format_project_summary(
        p, latest=baseline, surface_count=0, repo_count=0, account_count=0, database_count=0, version_count=1,
    )


@router.get("/{project_id}")
def get_project(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    surfaces = list(db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all())
    repos = list(db.scalars(select(ProjectRepoRow).where(ProjectRepoRow.project_id == project_id).order_by(ProjectRepoRow.created_at)).all())
    accounts = list(db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all())
    dbs = list(db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id)).all())
    contracts = list(db.scalars(select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)).all())
    versions = list(
        db.scalars(
            select(VersionRow)
            .where(VersionRow.project_id == project_id)
            .order_by(VersionRow.is_baseline.desc(), VersionRow.created_at.desc())
        ).all()
    )
    source_names: dict[str, list[str]] = {}
    for vid, name in db.execute(
        select(SourceSnapshotRow.version_id, SourceSnapshotRow.name)
        .join(VersionRow).where(VersionRow.project_id == project_id)
    ):
        source_names.setdefault(vid, []).append(name)
    return {
        **_format_project_summary(
            p, surface_count=len(surfaces), repo_count=len(repos), account_count=len(accounts),
            database_count=len(dbs), version_count=len(versions),
            latest=next((v for v in versions if not v.is_baseline), versions[0] if versions else None),
        ),
        "surfaces": [_surface_view(s) for s in surfaces],
        "repos": [_repo_view(r) for r in repos],
        "accounts": [_account_view(a) for a in accounts],
        "databases": [_db_view(d) for d in dbs],
        "contracts": [_contract_view(c) for c in contracts],
        "versions": [{**_version_view(v), "source_names": source_names.get(v.id, [])} for v in versions],
    }


@router.put("/{project_id}")
def update_project(project_id: str, body: ProjectPatch, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(p, k, v)
    db.commit()
    return get_project(project_id, user, db)


@router.get("/{project_id}/context-status")
def get_project_context_status(
    project_id: str,
    version_id: str | None = None,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """查询项目原生上下文挂载状态（多仓 Git、code_map 索引、只读库画像与脏数据、平台资产计数）。"""
    assert_project_access(db, user, project_id)
    if version_id:
        assert_writable_version(db, project_id, version_id)
    return ProjectContextHub.inspect_project_context_status(db, project_id, version_id)


@router.post("/{project_id}/context-refresh")
def refresh_project_context(
    project_id: str,
    body: ContextRefreshReq | None = None,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """强制刷新项目全仓 code_map 索引与只读数据库深层画像缓存。"""
    assert_project_access(db, user, project_id)
    # 先释放外层只读连接，再执行耗时较长的代码图谱与外部数据库画像刷新
    req = body or ContextRefreshReq()
    if req.version_id:
        assert_writable_version(db, project_id, req.version_id)
    db.close()
    return ProjectContextHub.refresh_project_context(
        project_id,
        db_names=req.db_names,
        version_id=req.version_id,
        refresh_code_map=req.refresh_code_map,
        force_refresh=True,
    )


@router.post("/{project_id}/autopilot/preview")
def preview_project_autopilot(
    project_id: str,
    body: AutopilotTriggerReq | None = None,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """只读预览全自动 AI 测试的范围、必测用例与脚本就绪状态。"""
    assert_project_access(db, user, project_id)
    req = body or AutopilotTriggerReq()
    req_version_id = (req.version_id or "").strip() or None
    if req_version_id:
        ver = db.get(VersionRow, req_version_id)
        if not ver or ver.project_id != project_id:
            raise HTTPException(status_code=404, detail="版本不存在")
    else:
        ver = db.scalar(
            select(VersionRow)
            .where(
                VersionRow.project_id == project_id,
                VersionRow.status == "active",
                VersionRow.is_baseline.is_(False),
            )
            .order_by(VersionRow.created_at.desc())
        )
        if not ver:
            raise HTTPException(status_code=400, detail="当前项目还没有可用的子版本")
    preview = preview_execution_scope(
        db,
        project_id,
        ver.id,
        requirement_ids=req.requirement_ids,
        include_regression=req.include_regression,
        kind="regression" if req.script_kind == "regression_api" else "requirement",
        build_id=req.build_id,
        environment=req.environment,
        is_baseline=bool(getattr(ver, "is_baseline", False)),
    )
    if not preview["valid"]:
        raise HTTPException(
            status_code=400,
            detail={
                "message": f"显式选择的需求不存在或不属于当前版本: {', '.join(preview['invalid_requirement_ids'])}",
                "invalid_requirement_ids": preview["invalid_requirement_ids"],
            },
        )
    return {"version_id": ver.id, "version_name": ver.name, **preview}


@router.post("/{project_id}/autopilot")
def start_project_autopilot(
    project_id: str,
    body: AutopilotTriggerReq | None = None,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """一键启动项目全自动 AI 测试流水线（7 阶段全智能体串联）。"""
    proj = assert_project_access(db, user, project_id)
    req = body or AutopilotTriggerReq()

    # 解析目标版本
    req_version_id = (req.version_id or "").strip() or None
    if req_version_id:
        # 全自动测试必须落到具体子版本；基线版本只做聚合展示
        ver = assert_writable_version(db, project_id, req_version_id)
    else:
        ver = db.scalar(
            select(VersionRow)
            .where(
                VersionRow.project_id == project_id,
                VersionRow.status == "active",
                VersionRow.is_baseline.is_(False),
            )
            .order_by(VersionRow.created_at.desc())
        )
    target_version = ver.id if ver else None
    # 前置信息充分性校验（至少具备代码库、系统入口地址、只读库、知识库、需求或项目简介之一）
    has_repo = bool(collect_project_repos(db, project_id, target_version))
    has_surface_url = any(
        (s.base_url or "").strip()
        for s in db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    )
    has_db = db.scalar(select(ProjectDatabaseRow.id).where(ProjectDatabaseRow.project_id == project_id).limit(1)) is not None
    has_doc = db.scalar(select(KnowledgeDocRow.id).where(KnowledgeDocRow.project_id == project_id).limit(1)) is not None
    has_req = db.scalar(select(RequirementRow.id).where(RequirementRow.project_id == project_id, RequirementRow.version_id == target_version).limit(1)) is not None
    has_desc = bool((proj.description or "").strip())
    if not (has_repo or has_surface_url or has_db or has_doc or has_req or has_desc):
        raise HTTPException(
            status_code=400,
            detail="项目信息不足，无法启动全自动 AI 测试：请至少配置代码仓库、系统访问地址、只读数据库、知识库文档、版本需求或项目简介中的一项。",
        )

    if not ver:
        raise HTTPException(400, "当前项目没有可用的子版本，请先在版本目录新建子版本。")

    # 2b. 校验显式 requirement_ids（存在性及归属当前版本）
    if req.requirement_ids:
        _, invalid_reqs = resolve_scope_requirements(db, project_id, ver.id, req.requirement_ids)
        if invalid_reqs:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": f"显式选择的需求不存在或不属于当前版本: {', '.join(invalid_reqs)}",
                    "invalid_requirement_ids": invalid_reqs,
                },
            )

    db.get(ProjectRow, project_id, with_for_update=True)
    # 3. 并发保护：默认禁止同一项目并发执行多个全自动流水线
    if not req.force:
        running_task = db.scalar(
            select(AgentTaskRow).where(
                AgentTaskRow.project_id == project_id,
                AgentTaskRow.workflow == "full_auto",
                AgentTaskRow.status.in_(["queued","running"]),
            ).with_for_update()
        )
        if running_task:
            raise HTTPException(
                status_code=409,
                detail=f"当前项目已有正在运行的全自动 AI 测试流水线（任务 {running_task.id}），请等待完成或勾选强制启动。",
            )

    norm_model = (req.model or "").strip() or None
    task = AgentTaskRow(
        project_id=project_id,
        version_id=ver.id,
        workflow="full_auto",
        model=norm_model or "",
        payload={**req.model_dump(), "model": norm_model, "version_id": ver.id, "created_by": user.username},
        created_by=user.username,
    )
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {
        "task_id": task.id,
        "project_id": project_id,
        "version_id": ver.id,
        "version_name": ver.name,
        "status": task.status,
    }


class ResumeRequest(BaseModel):
    from_stage: int = Field(ge=1, le=7)
    confirm_effects: bool = False
    report_only: bool = False


@router.post("/{project_id}/autopilot/{task_id}/resume")
def resume_autopilot(
    project_id: str, task_id: str, body: ResumeRequest,
    user: UserRow = Depends(require_qa), db: Session = Depends(get_session),
) -> dict:
    """新任务只继承服务端保存的参数，不能在续跑时替换构建、环境或测试范围。"""
    from aqa.workflows.checkpoints import checkpoint

    assert_project_access(db, user, project_id)
    # 两个续跑请求可能同时发现没有活跃任务，先锁同一项目行，把检查和入队串行化。
    db.get(ProjectRow, project_id, with_for_update=True)
    parent = db.get(AgentTaskRow, task_id)
    if not parent or parent.project_id != project_id or parent.workflow != "full_auto" or not parent.version_id:
        raise HTTPException(404, "原任务不存在或未绑定版本")
    if body.report_only and body.from_stage != 7:
        raise HTTPException(422, "仅第 7 阶段可选择只生成报告")
    if not body.report_only and not body.confirm_effects:
        raise HTTPException(409, "续跑可能新增用例、执行脚本或点击业务页面，请明确确认")
    if db.scalar(select(AgentTaskRow.id).filter_by(project_id=project_id, workflow="full_auto").where(
        AgentTaskRow.status.in_(("queued", "running"))
    ).with_for_update()):
        raise HTTPException(409, "已有进行中的全自动任务")
    # 入队时尽早报告失效原因。排队期间输入仍可能变化，流水线启动时会再次检查。
    try:
        checkpoint(db, project_id, parent.version_id, parent.id, body.from_stage)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    options = AutopilotTriggerReq.model_validate(parent.payload or {}).model_dump()
    options.update(version_id=parent.version_id, force=False, created_by=user.username,
                   resume_from=parent.id, from_stage=body.from_stage, report_only=body.report_only)
    task = AgentTaskRow(project_id=project_id, version_id=parent.version_id, workflow="full_auto",
                        model=parent.model, payload=options, created_by=user.username)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {"task_id": task.id, "resume_from": parent.id, "from_stage": body.from_stage}


@router.delete("/{project_id}")
def delete_project(project_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    delete_with_snapshots(db, p)
    return {"deleted": project_id}


def _sync_surface_host_to_project(db: Session, project_id: str, base_url: str) -> None:
    host = (urlparse((base_url or "").strip()).hostname or "").strip()
    if not host:
        return
    proj = db.get(ProjectRow, project_id)
    if not proj:
        return
    hosts = list(proj.allowed_hosts or [])
    if host not in hosts:
        hosts.append(host)
        proj.allowed_hosts = hosts


# ---- 多端配置
@router.post("/{project_id}/surfaces")
def create_surface(project_id: str, body: SurfaceIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    s = AppSurfaceRow(project_id=project_id, **body.model_dump())
    db.add(s)
    _sync_surface_host_to_project(db, project_id, body.base_url)
    db.commit()
    return _surface_view(s)


@router.put("/{project_id}/surfaces/{surface_id}")
def update_surface(project_id: str, surface_id: str, body: SurfaceIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    s = db.get(AppSurfaceRow, surface_id)
    if not s or s.project_id != project_id:
        raise HTTPException(status_code=404, detail="端配置不存在")
    for k, v in body.model_dump().items():
        setattr(s, k, v)
    _sync_surface_host_to_project(db, project_id, body.base_url)
    db.commit()
    return _surface_view(s)


@router.delete("/{project_id}/surfaces/{surface_id}")
def delete_surface(project_id: str, surface_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    s = db.get(AppSurfaceRow, surface_id)
    if s and s.project_id == project_id:
        db.delete(s)
        db.commit()
    return {"deleted": surface_id}


# ---- 多账号配置（账号 A / B / C）
@router.post("/{project_id}/accounts")
def create_account(project_id: str, body: AccountIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    a = ProjectAccountRow(
        project_id=project_id, alias=body.alias, role=body.role, surface_code=body.surface_code,
        description=body.description, auth_override=body.auth_override, attributes=body.attributes,
        credentials_encrypted=encrypt_creds_dict(body.credentials),
    )
    db.add(a)
    db.commit()
    return _account_view(a)


@router.put("/{project_id}/accounts/{account_id}")
def update_account(project_id: str, account_id: str, body: AccountIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    a = db.get(ProjectAccountRow, account_id)
    if not a or a.project_id != project_id:
        raise HTTPException(status_code=404, detail="账号不存在")
    a.alias = body.alias
    a.role = body.role
    a.surface_code = body.surface_code
    a.description = body.description
    a.auth_override = body.auth_override
    a.attributes = body.attributes
    a.credentials_encrypted = encrypt_creds_dict(body.credentials, a.credentials_encrypted)
    db.commit()
    return _account_view(a)


@router.delete("/{project_id}/accounts/{account_id}")
def delete_account(project_id: str, account_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    a = db.get(ProjectAccountRow, account_id)
    if a and a.project_id == project_id:
        db.delete(a)
        db.commit()
    return {"deleted": account_id}


# ---- 多代码库配置
@router.post("/{project_id}/repos")
def create_repo(project_id: str, body: RepoIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    data = body.model_dump()
    data["local_path"] = normalize_local_path(data.get("local_path"))
    r = ProjectRepoRow(project_id=project_id, **data)
    db.add(r)
    db.commit()
    return _repo_view(r)


@router.put("/{project_id}/repos/{repo_id}")
def update_repo(project_id: str, repo_id: str, body: RepoIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = db.get(ProjectRepoRow, repo_id)
    if not r or r.project_id != project_id:
        raise HTTPException(status_code=404, detail="代码库不存在")
    data = body.model_dump()
    data["local_path"] = normalize_local_path(data.get("local_path"))
    for k, v in data.items():
        setattr(r, k, v)
    db.commit()
    return _repo_view(r)


@router.delete("/{project_id}/repos/{repo_id}")
def delete_repo(project_id: str, repo_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    r = db.get(ProjectRepoRow, repo_id)
    if r and r.project_id == project_id:
        db.delete(r)
        db.commit()
    return {"deleted": repo_id}


# ---- 只读数据库（支持多库 + 地址/端口/库名/用户名/密码结构化配置，兼容旧 DSN/环境变量）
@router.post("/{project_id}/databases")
def create_database(project_id: str, body: DatabaseIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    clean_name = clip_str(body.name, 64)
    if db.scalar(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id, ProjectDatabaseRow.name == clean_name)):
        raise HTTPException(status_code=409, detail=f"数据库名称 {clean_name} 已存在")
    row = ProjectDatabaseRow(
        project_id=project_id,
        name=clean_name,
        db_type=body.db_type,
        host=body.host.strip(),
        port=body.port,
        database=body.database.strip(),
        username=body.username.strip(),
        password_encrypted=maybe_encrypt(body.password) if body.password else "",
        dsn_encrypted=maybe_encrypt(body.dsn) if body.dsn else "",
        dsn_env=body.dsn_env.strip(),
        description=body.description,
        max_rows=body.max_rows,
    )
    db.add(row)
    db.commit()
    return _db_view(row)


@router.put("/{project_id}/databases/{db_id}")
def update_database(project_id: str, db_id: str, body: DatabaseIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(ProjectDatabaseRow, db_id)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="数据库配置不存在")
    dup = db.scalar(
        select(ProjectDatabaseRow).where(
            ProjectDatabaseRow.project_id == project_id,
            ProjectDatabaseRow.name == body.name.strip(),
            ProjectDatabaseRow.id != db_id,
        )
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"数据库名称 {body.name} 已存在")
    row.name = body.name.strip()
    row.db_type = body.db_type
    row.host = body.host.strip()
    row.port = body.port
    row.database = body.database.strip()
    row.username = body.username.strip()
    if body.password:
        row.password_encrypted = maybe_encrypt(body.password)
    if body.dsn:
        row.dsn_encrypted = maybe_encrypt(body.dsn)
    row.dsn_env = body.dsn_env.strip()
    row.description = body.description
    row.max_rows = body.max_rows
    db.commit()
    return _db_view(row)


@router.delete("/{project_id}/databases/{db_id}")
def delete_database(project_id: str, db_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(ProjectDatabaseRow, db_id)
    if row and row.project_id == project_id:
        db.delete(row)
        db.commit()
    return {"deleted": db_id}


@router.post("/{project_id}/databases/{db_id}/test")
def test_database(project_id: str, db_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(ProjectDatabaseRow, db_id)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="数据库配置不存在")
    cfg, extra_env = db_to_project_config(db, project_id)
    db_name = row.name
    db.close()  # 测试外部 MySQL 连通性前释放平台库连接
    try:
        rows = ReadonlyDB(cfg, dsn_overrides=extra_env).query(db_name, "SELECT 1 AS ok")
        return {"ok": True, "sample": rows}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# ---- 端间契约（多端交互关联）
@router.post("/{project_id}/contracts")
def create_contract(project_id: str, body: ContractIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = SurfaceContractRow(project_id=project_id, **body.model_dump())
    db.add(row)
    db.commit()
    return _contract_view(row)


@router.put("/{project_id}/contracts/{contract_id}")
def update_contract(project_id: str, contract_id: str, body: ContractIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(SurfaceContractRow, contract_id)
    if not row or row.project_id != project_id:
        raise HTTPException(status_code=404, detail="找不到这条跨端联动记录。")
    for k, v in body.model_dump().items():
        setattr(row, k, v)
    db.commit()
    return _contract_view(row)


@router.delete("/{project_id}/contracts/{contract_id}")
def delete_contract(project_id: str, contract_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    row = db.get(SurfaceContractRow, contract_id)
    if row and row.project_id == project_id:
        db.delete(row)
        db.commit()
    return {"deleted": contract_id}


# ---- 版本目录（支持新增 / 编辑 / 删除）
@router.get("/{project_id}/versions")
def list_versions(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    assert_project_access(db, user, project_id)
    rows = db.scalars(
        select(VersionRow)
        .where(VersionRow.project_id == project_id)
        .order_by(VersionRow.is_baseline.desc(), VersionRow.created_at.desc())
    ).all()
    return [_version_view(v) for v in rows]


@router.post("/{project_id}/versions")
def create_version(project_id: str, body: VersionIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    if db.scalar(select(VersionRow).where(VersionRow.project_id == project_id, VersionRow.name == body.name)):
        raise HTTPException(status_code=409, detail=f"版本 {body.name} 已存在")
    if body.name == BASELINE_NAME:
        raise HTTPException(status_code=409, detail=f"{BASELINE_NAME} 是「全部版本」的系统保留名称，请使用其他子版本名称")
    v = VersionRow(project_id=project_id, **body.model_dump())
    db.add(v)
    db.commit()
    return _version_view(v)


@router.put("/{project_id}/versions/{version_id}")
def update_version(project_id: str, version_id: str, body: VersionIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    v = db.get(VersionRow, version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    duplicate = db.scalar(
        select(VersionRow).where(
            VersionRow.project_id == project_id,
            VersionRow.name == body.name,
            VersionRow.id != version_id,
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail=f"版本名称 {body.name} 已存在")
    if body.name == BASELINE_NAME and not getattr(v, "is_baseline", False):
        raise HTTPException(status_code=409, detail=f"{BASELINE_NAME} 是「全部版本」的系统保留名称，请使用其他子版本名称")
    v.name = body.name
    v.description = body.description
    v.status = body.status
    db.commit()
    return _version_view(v)


@router.delete("/{project_id}/versions/{version_id}")
def delete_version(project_id: str, version_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    v = db.get(VersionRow, version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    if getattr(v, "is_baseline", False):
        raise HTTPException(status_code=400, detail="「全部版本」用于汇总整个项目的测试记录，不能删除。")
    delete_with_snapshots(db, v)
    return {"deleted": version_id}
