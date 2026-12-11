"""数据库连接与会话管理（PostgreSQL 为主，本地单测与免装库开发自动回退 SQLite）。"""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from aqa.config import workspace_root


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def database_url() -> str:
    env = os.environ.get("AQA_DATABASE_URL", "").strip()
    if env:
        return env
    db_file = workspace_root() / "aqa_platform.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{db_file}"


def _sqlite_cross_container_mode() -> bool:
    """Docker 容器通过共享卷（VirtioFS/bind mount）访问宿主机 SQLite 时禁用 WAL。

    WAL 依赖同一内核的 `-shm` 共享内存；macOS 宿主机与 Linux 容器分属不同内核，
    启用 WAL 会导致容器读不到宿主机刚提交的记录甚至截断 WAL。
    """
    return (
        os.environ.get("AQA_SANDBOX", "").strip() == "1"
        or os.environ.get("AQA_EXECUTION_MODE", "").strip().lower() == "docker"
    )


def get_engine(url: str | None = None) -> Engine:
    global _engine, _session_factory
    target = url or database_url()
    if _engine is None or str(_engine.url) != target:
        connect_args = {"check_same_thread": False, "timeout": 30} if target.startswith("sqlite") else {}
        _engine = create_engine(target, future=True, pool_pre_ping=True, connect_args=connect_args)
        if target.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _configure_sqlite(dbapi_conn, _conn_record):  # type: ignore[no-untyped-def]
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                if _sqlite_cross_container_mode():
                    cur.execute("PRAGMA journal_mode=DELETE")
                    cur.execute("PRAGMA synchronous=FULL")
                else:
                    cur.execute("PRAGMA journal_mode=WAL")
                    cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()
        _session_factory = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False, class_=Session)
    return _engine


def reset_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def init_db(url: str | None = None) -> Engine:
    from sqlalchemy import inspect, text

    import aqa.db.tables  # noqa: F401

    eng = get_engine(url)
    Base.metadata.create_all(eng)
    # 轻量列补齐：兼容已存在的本地库平滑升级
    insp = inspect(eng)
    if insp.has_table("agent_tasks"):
        existing_cols = {c["name"] for c in insp.get_columns("agent_tasks")}
        with eng.begin() as conn:
            if "execution_mode" not in existing_cols:
                conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN execution_mode VARCHAR(24) DEFAULT 'local'"))
            if "container_ref" not in existing_cols:
                conn.execute(text("ALTER TABLE agent_tasks ADD COLUMN container_ref VARCHAR(128) DEFAULT ''"))
    if insp.has_table("project_databases"):
        existing_db_cols = {c["name"] for c in insp.get_columns("project_databases")}
        db_upgrades = [
            ("db_type", "VARCHAR(24) DEFAULT 'mysql'"),
            ("host", "VARCHAR(256) DEFAULT ''"),
            ("port", "INTEGER DEFAULT 3306"),
            ("database", "VARCHAR(128) DEFAULT ''"),
            ("username", "VARCHAR(128) DEFAULT ''"),
            ("password_encrypted", "TEXT DEFAULT ''"),
        ]
        with eng.begin() as conn:
            for col_name, col_ddl in db_upgrades:
                if col_name not in existing_db_cols:
                    conn.execute(text(f"ALTER TABLE project_databases ADD COLUMN {col_name} {col_ddl}"))
    if insp.has_table("test_scripts"):
        existing_script_cols = {c["name"] for c in insp.get_columns("test_scripts")}
        with eng.begin() as conn:
            if "verification_status" not in existing_script_cols:
                conn.execute(text("ALTER TABLE test_scripts ADD COLUMN verification_status VARCHAR(24) DEFAULT 'passed'"))
            if "verification_note" not in existing_script_cols:
                conn.execute(text("ALTER TABLE test_scripts ADD COLUMN verification_note TEXT DEFAULT ''"))
    # 兼容旧库：将 test_reviews.requirement_id 放开为可空，以支持无需求文档的自主用例评审
    if insp.has_table("test_reviews"):
        rev_cols = {c["name"]: c for c in insp.get_columns("test_reviews")}
        req_col = rev_cols.get("requirement_id")
        if req_col and not req_col.get("nullable", True):
            if str(eng.url).startswith("sqlite"):
                with eng.begin() as conn:
                    conn.execute(text("PRAGMA foreign_keys=OFF"))
                    conn.execute(text("ALTER TABLE test_reviews RENAME TO _test_reviews_old"))
                    conn.execute(
                        text(
                            "CREATE TABLE test_reviews ("
                            "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                            "project_id VARCHAR(64) NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
                            "version_id VARCHAR(36) NOT NULL REFERENCES versions(id) ON DELETE CASCADE, "
                            "requirement_id VARCHAR(36) REFERENCES requirements(id) ON DELETE SET NULL, "
                            "checklist_id VARCHAR(36) REFERENCES review_checklists(id) ON DELETE SET NULL, "
                            "model VARCHAR(64) NOT NULL, summary TEXT NOT NULL, items JSON NOT NULL, "
                            "missing_scenarios JSON NOT NULL, status VARCHAR(24) NOT NULL, "
                            "created_by VARCHAR(64) NOT NULL, created_at DATETIME NOT NULL)"
                        )
                    )
                    conn.execute(
                        text(
                            "INSERT INTO test_reviews SELECT id, project_id, version_id, requirement_id, checklist_id, "
                            "model, summary, items, missing_scenarios, status, created_by, created_at FROM _test_reviews_old"
                        )
                    )
                    conn.execute(text("DROP TABLE _test_reviews_old"))
                    conn.execute(text("PRAGMA foreign_keys=ON"))
            else:
                with eng.begin() as conn:
                    conn.execute(text("ALTER TABLE test_reviews ALTER COLUMN requirement_id DROP NOT NULL"))
    return eng


def get_session() -> Generator[Session, None, None]:
    if _session_factory is None:
        init_db()
    assert _session_factory is not None
    db = _session_factory()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    if _session_factory is None:
        init_db()
    assert _session_factory is not None
    db = _session_factory()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def storage_root() -> Path:
    root = Path(os.environ.get("AQA_STORAGE_DIR", workspace_root() / "storage")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root
