"""项目管理、多端多仓配置、多账号（4 种认证策略）、只读库、端间契约与版本目录 CRUD。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import (
    assert_project_access,
    encrypt_creds_dict,
    get_current_user,
    mask_creds_dict,
    maybe_encrypt,
    require_qa,
)
from aqa.db.session import get_session
from aqa.db.tables import (
    AppSurfaceRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectMemberRow,
    ProjectRepoRow,
    ProjectRow,
    SurfaceContractRow,
    UserRow,
    VersionRow,
)
from aqa.db.utils import normalize_local_path
from aqa.runtime.db import ReadonlyDB
from aqa.workflows_db import db_to_project_config

router = APIRouter(prefix="/projects", tags=["Projects"])


class ProjectIn(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9\-]{1,60}$")
    code: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,16}$")
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    data_prefix: str = "[AQA-TEST]"
    default_auth: dict[str, Any] = Field(default_factory=lambda: {"strategy": "ai_auto", "options": {}})
    default_headers: dict[str, str] = Field(default_factory=dict)
    allowed_hosts: list[str] = Field(default_factory=list)
    timeout_s: float = 20.0
    auto_confirm_repro_defect: bool = False


class ProjectPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    data_prefix: str | None = None
    default_auth: dict[str, Any] | None = None
    default_headers: dict[str, str] | None = None
    allowed_hosts: list[str] | None = None
    timeout_s: float | None = None
    auto_confirm_repro_defect: bool | None = None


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
    db_type: str = Field(default="mysql", pattern="^(mysql|postgres)$")
    host: str = ""
    port: int = Field(default=3306, ge=1, le=65535)
    database: str = ""
    username: str = ""
    password: str = ""
    dsn: str = ""
    dsn_env: str = ""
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


def _project_summary(db: Session, p: ProjectRow) -> dict[str, Any]:
    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == p.id)).all()
    repos = db.scalars(select(ProjectRepoRow).where(ProjectRepoRow.project_id == p.id)).all()
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == p.id)).all()
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == p.id)).all()
    versions = db.scalars(select(VersionRow).where(VersionRow.project_id == p.id).order_by(VersionRow.created_at.desc())).all()
    return {
        "id": p.id, "code": p.code, "name": p.name, "description": p.description,
        "data_prefix": p.data_prefix, "default_auth": p.default_auth, "default_headers": p.default_headers,
        "allowed_hosts": p.allowed_hosts, "timeout_s": p.timeout_s,
        "auto_confirm_repro_defect": p.auto_confirm_repro_defect,
        "surface_count": len(surfaces), "repo_count": len(repos), "account_count": len(accounts),
        "database_count": len(dbs), "version_count": len(versions),
        "latest_version": {"id": versions[0].id, "name": versions[0].name} if versions else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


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
        "port": d.port or (5432 if (d.db_type or "").startswith("postgres") else 3306),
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
            "status": v.status, "created_at": v.created_at.isoformat()}


@router.get("")
def list_projects(user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> list[dict]:
    if user.role == "admin":
        rows = db.scalars(select(ProjectRow).order_by(ProjectRow.created_at)).all()
    else:
        pids = db.scalars(select(ProjectMemberRow.project_id).where(ProjectMemberRow.user_id == user.id)).all()
        rows = db.scalars(select(ProjectRow).where(ProjectRow.id.in_(pids))).all() if pids else []
    return [_project_summary(db, p) for p in rows]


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
    db.add(VersionRow(project_id=p.id, name="v1.0.0", description="初始版本", status="active"))
    db.commit()
    return _project_summary(db, p)


@router.get("/{project_id}")
def get_project(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    repos = db.scalars(select(ProjectRepoRow).where(ProjectRepoRow.project_id == project_id).order_by(ProjectRepoRow.created_at)).all()
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id)).all()
    contracts = db.scalars(select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)).all()
    versions = db.scalars(select(VersionRow).where(VersionRow.project_id == project_id).order_by(VersionRow.created_at.desc())).all()
    return {
        **_project_summary(db, p),
        "surfaces": [_surface_view(s) for s in surfaces],
        "repos": [_repo_view(r) for r in repos],
        "accounts": [_account_view(a) for a in accounts],
        "databases": [_db_view(d) for d in dbs],
        "contracts": [_contract_view(c) for c in contracts],
        "versions": [_version_view(v) for v in versions],
    }


@router.put("/{project_id}")
def update_project(project_id: str, body: ProjectPatch, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(p, k, v)
    db.commit()
    return get_project(project_id, user, db)


@router.delete("/{project_id}")
def delete_project(project_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    p = assert_project_access(db, user, project_id)
    db.delete(p)
    db.commit()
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
    if db.scalar(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id, ProjectDatabaseRow.name == body.name)):
        raise HTTPException(status_code=409, detail=f"数据库名称 {body.name} 已存在")
    row = ProjectDatabaseRow(
        project_id=project_id,
        name=body.name.strip(),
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
    import os

    old = {k: os.environ.get(k) for k in extra_env}
    os.environ.update(extra_env)
    try:
        rows = ReadonlyDB(cfg).query(row.name, "SELECT 1 AS ok")
        return {"ok": True, "sample": rows}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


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
        raise HTTPException(status_code=404, detail="端间契约不存在")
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
    rows = db.scalars(select(VersionRow).where(VersionRow.project_id == project_id).order_by(VersionRow.created_at.desc())).all()
    return [_version_view(v) for v in rows]


@router.post("/{project_id}/versions")
def create_version(project_id: str, body: VersionIn, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)) -> dict:
    assert_project_access(db, user, project_id)
    if db.scalar(select(VersionRow).where(VersionRow.project_id == project_id, VersionRow.name == body.name)):
        raise HTTPException(status_code=409, detail=f"版本 {body.name} 已存在")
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
    db.delete(v)
    db.commit()
    return {"deleted": version_id}
