"""数据库层通用辅助：组装数据库连接串与汇聚项目多代码仓库（独立仓库 + 端挂载仓库统一去重）。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.tables import AppSurfaceRow, ProjectDatabaseRow, ProjectRepoRow
from aqa.secrets import decrypt_value


def normalize_local_path(raw: str | None) -> str:
    """容错修正本地代码库路径：支持 ~ 展开，以及 macOS/Linux 下漏打开头斜杠（如 Users/xxx/...）自动补齐。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("~"):
        s = str(Path(s).expanduser())
    if not s.startswith("/") and not re.match(r"^[A-Za-z]:[/\\]", s) and not Path(s).exists() and Path("/" + s).exists():
        return "/" + s
    return s


def db_env_key(d: ProjectDatabaseRow) -> str:
    return d.dsn_env or f"AQA_DB_{re.sub(r'[^A-Za-z0-9]', '_', d.name).upper()}_DSN"


def build_database_dsn(d: ProjectDatabaseRow) -> str:
    """根据结构化连接信息（地址/端口/库名/用户名/密码）或旧版加密 DSN 组装连接串；未配置时返回空串。"""
    host = (d.host or "").strip()
    if host:
        db_type = (d.db_type or "mysql").lower().strip()
        is_pg = db_type.startswith("postgres")
        scheme = "postgresql" if is_pg else "mysql+pymysql"
        port = d.port or (5432 if is_pg else 3306)
        # 容错：若用户在地址框顺手写了 host:port，自动拆分
        if ":" in host and not host.startswith("[") and host.count(":") == 1:
            h_part, p_part = host.split(":", 1)
            if p_part.isdigit():
                host = h_part.strip()
                port = int(p_part)
        user = quote_plus((d.username or "").strip())
        pwd = quote_plus(decrypt_value(d.password_encrypted)) if d.password_encrypted else ""
        if user and pwd:
            auth = f"{user}:{pwd}@"
        elif user:
            auth = f"{user}@"
        else:
            auth = ""
        db_name = (d.database or "").strip().lstrip("/")
        db_part = f"/{db_name}" if db_name else ""
        return f"{scheme}://{auth}{host}:{port}{db_part}"
    if d.dsn_encrypted:
        return decrypt_value(d.dsn_encrypted)
    if d.dsn_env:
        return os.environ.get(d.dsn_env, "")
    return ""


def collect_project_repos(db: Session, project_id: str) -> list[dict[str, Any]]:
    """统一汇总项目下所有代码仓库：优先读取独立的 project_repos，同时兼容旧版绑定在系统入口上的仓库，自动去重。"""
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

    return out
