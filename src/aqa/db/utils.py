"""数据库层通用辅助：组装 MySQL 只读连接串、顺序编号生成、汇聚项目多代码仓库与 DB->Runtime 配置桥接。"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from aqa.common import rewrite_loopback_url
from aqa.config import (
    Account,
    AuthConfig,
    DatabaseConfig,
    EnvironmentConfig,
    ProjectConfig,
    RepoConfig,
)
from aqa.db.case_batch import first_case_number
from aqa.db.sources import with_version_sources
from aqa.db.tables import (
    AppSurfaceRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectRepoRow,
    ProjectRow,
    RequirementRow,
    TestCaseRow,
    VersionRow,
)
from aqa.secrets import decrypt_value


def normalize_local_path(raw: str | None) -> str:
    """容错修正本地代码库路径：支持 `~` 展开及 POSIX 漏写开头 `/` 时自动补齐。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("~"):
        s = str(Path(s).expanduser())
    if not s.startswith("/") and not re.match(r"^[A-Za-z]:[/\\]", s) and not Path(s).exists() and Path("/" + s).exists():
        return "/" + s
    return s


def db_env_key(d: ProjectDatabaseRow) -> str:
    """返回只读库对应的环境变量键名（供沙箱子进程注入 DSN）。"""
    return d.dsn_env or f"AQA_DB_{re.sub(r'[^A-Za-z0-9]', '_', d.name).upper()}_DSN"


def build_database_dsn(d: ProjectDatabaseRow) -> str:
    """根据结构化连接信息构造 MySQL 连接串（使用 `sqlalchemy.engine.URL.create` 保证特殊字符安全）。

    若未填写 `host`，则按顺序回退读取 `dsn_encrypted`（兼容旧记录与单元测试显式 SQLite URL）
    与环境变量 `dsn_env`；均未配置时返回空串。
    """
    host = (d.host or "").strip()
    if host:
        db_type = (d.db_type or "mysql").lower().strip()
        if db_type and not db_type.startswith("mysql"):
            raise ValueError(f"被测只读数据库仅支持 MySQL，收到不支持的类型: {db_type!r}")
        port = d.port or 3306
        # 容错：若用户在地址框顺手填写了 `host:port`，自动拆分
        if ":" in host and not host.startswith("[") and host.count(":") == 1:
            h_part, p_part = host.split(":", 1)
            if p_part.isdigit():
                host = h_part.strip()
                port = int(p_part)
        username = (d.username or "").strip() or None
        password = decrypt_value(d.password_encrypted) if d.password_encrypted else None
        database = (d.database or "").strip().lstrip("/") or None
        sa_url = URL.create(
            drivername="mysql+pymysql",
            username=username,
            password=password or None,
            host=host,
            port=port,
            database=database,
            query={"charset": "utf8mb4"},
        )
        return sa_url.render_as_string(hide_password=False)
    if d.dsn_encrypted:
        return decrypt_value(d.dsn_encrypted)
    if d.dsn_env:
        return os.environ.get(d.dsn_env, "")
    return ""


def next_seq_code(db: Session, model_cls: Any, project_id: str, prefix: str, *, width: int = 4) -> str:
    """为项目下按 `<prefix>-<NNNN>` 编号的资源生成下一个递增编号。"""
    # 手动新增与批量生成共用编号分配逻辑，避免并发写入时各自取到相同的起始编号。
    if model_cls is TestCaseRow:
        return f"{prefix}-{first_case_number(db, project_id, prefix):0{width}d}"
    codes = db.scalars(select(model_cls.code).where(model_cls.project_id == project_id)).all()
    nums = [0]
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    for c in codes:
        m = pattern.match(c or "")
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}-{max(nums) + 1:0{width}d}"


def lock_requirement_version(db: Session, version_id: str) -> None:
    """同一版本的手动新建、附件导入和历史用例同步串行分配需求编号。"""
    db.execute(select(VersionRow.id).where(VersionRow.id == version_id).with_for_update()).one()


def next_requirement_number(codes: Iterable[str]) -> int:
    numbers = (int(m[1]) for code in codes if (m := re.fullmatch(r"REQ-([0-9]+)", code.strip(), re.IGNORECASE)))
    return max(numbers, default=0) + 1


def next_requirement_code(db: Session, version_id: str) -> str:
    lock_requirement_version(db, version_id)
    codes = db.scalars(select(RequirementRow.code).where(RequirementRow.version_id == version_id).with_for_update())
    return f"REQ-{next_requirement_number(codes):03d}"


def collect_project_repos(db: Session, project_id: str, version_id: str | None = None) -> list[dict[str, Any]]:
    """统一汇总项目下所有代码仓库：优先读取独立 `project_repos`，同时兼容端挂载仓库并去重。"""
    repo_rows = db.scalars(
        select(ProjectRepoRow).where(ProjectRepoRow.project_id == project_id).order_by(ProjectRepoRow.created_at)
    ).all()
    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()

    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for r in repo_rows:
        lp = normalize_local_path(r.local_path)
        key = lp or (r.git_url or "").strip() or f"repo:{r.id}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(
            {
                "name": r.name,
                "repo_type": r.repo_type,
                "local_path": lp,
                "git_url": (r.git_url or "").strip(),
                "branch": r.branch or "main",
                "docs_dir": r.docs_dir or "docs",
                "surface_code": r.surface_code or "",
                "description": r.description or "",
            }
        )

    # 兼容旧项目直接挂在入口上的仓库。同一路径已单独配置时保留独立仓库的分支和文档目录。
    for s in surfaces:
        lp = normalize_local_path(s.repo_path)
        gu = (s.repo_git_url or "").strip()
        if not lp and not gu:
            continue
        key = lp or gu
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(
            {
                "name": s.repo_name or s.name or s.code,
                "repo_type": "frontend" if s.kind in ("web", "h5", "miniapp") else "backend",
                "local_path": lp,
                "git_url": gu,
                "branch": s.repo_branch or "main",
                "docs_dir": s.docs_dir or "docs",
                "surface_code": s.code,
                "description": f"关联入口：{s.name}",
            }
        )

    return with_version_sources(db, project_id, version_id, out) if version_id else out


def build_project_config(
    db: Session, project_id: str, version_id: str | None = None
) -> tuple[ProjectConfig, dict[str, str], list[dict[str, Any]]]:
    """将数据库中的项目配置组装为运行时 `ProjectConfig`、DSN 覆盖字典与仓库元数据清单。

    统一替代原先在 `context/hub.py` 与 `workflows_db.py` 中重复维护的两份桥接实现。
    """
    proj = db.get(ProjectRow, project_id)
    if not proj:
        raise KeyError(f"项目不存在: {project_id}")
    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id)).all()
    repo_entries = collect_project_repos(db, project_id, version_id)

    rewrite = os.environ.get("AQA_REWRITE_LOCALHOST", "").strip()
    rw = (lambda u: rewrite_loopback_url(u, rewrite)) if rewrite else (lambda u: u)

    base_urls = {s.code: rw(s.base_url.strip()) for s in surfaces if s.base_url}

    repos: list[RepoConfig] = []
    for entry in repo_entries:
        lp = entry.get("local_path") or ""
        if lp:
            repos.append(
                RepoConfig(
                    name=entry.get("name") or "repo",
                    path=Path(lp),
                    docs_dir=entry.get("docs_dir") or "docs",
                    git_url=entry.get("git_url") or None,
                )
            )

    db_cfgs: dict[str, DatabaseConfig] = {}
    extra_env: dict[str, str] = {}
    for d in dbs:
        env_key = db_env_key(d)
        resolved = build_database_dsn(d)
        if resolved:
            extra_env[env_key] = rw(resolved)
        db_cfgs[d.name] = DatabaseConfig(dsn_env=env_key, description=d.description or "", max_rows=d.max_rows or 200)

    auth_raw = proj.default_auth or {}
    auth_cfg = AuthConfig(
        strategy=auth_raw.get("strategy") or "ai_auto",
        plugin=auth_raw.get("plugin"),
        options=auth_raw.get("options") or {},
    )
    acc_models = [
        Account(
            alias=a.alias,
            role=a.role,
            surface=a.surface_code,
            description=a.description,
            auth_override=a.auth_override,
            attributes=a.attributes or {},
            credentials=a.credentials_encrypted or {},
        )
        for a in accounts
    ]
    allowed_hosts = list(proj.allowed_hosts or [])
    if rewrite and rewrite not in allowed_hosts:
        allowed_hosts.append(rewrite)

    cfg = ProjectConfig(
        id=proj.id,
        code=proj.code,
        name=proj.name,
        description=proj.description or "",
        repos=repos,
        environment=EnvironmentConfig(
            base_urls=base_urls,
            allowed_hosts=allowed_hosts,
            data_prefix=proj.data_prefix or "[AQA-TEST]",
            default_headers=dict(proj.default_headers or {}),
            timeout_s=float(proj.timeout_s or 20.0),
        ),
        databases=db_cfgs,
        auth=auth_cfg,
        accounts=acc_models,
        agent_skills={"skills": proj.agent_skills or []},
    )
    return cfg, extra_env, repo_entries
