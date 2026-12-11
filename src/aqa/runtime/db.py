"""只读数据库访问（脚本运行时与 Agent 的 MCP 工具共用）及账号会话互斥锁。"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from aqa.config import ProjectConfig
from aqa.guard.sql import check_readonly_sql

_ACTOR_LOCKS_GUARD = threading.Lock()
_ACTOR_LOCKS: dict[tuple[str, str], threading.RLock] = {}


@contextlib.contextmanager
def actor_session_lock(project_id: str, actor_alias: str | None = None) -> Iterator[None]:
    """按 (project_id, actor_alias) 串行化同一测试账号的会话操作，防止并发登录互踢 SSO Token。"""
    key = (str(project_id or "__default__"), (actor_alias or "").strip() or "__anon__")
    with _ACTOR_LOCKS_GUARD:
        lock = _ACTOR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ACTOR_LOCKS[key] = lock
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _sqlite_path_from_dsn(dsn: str) -> str:
    """将 sqlite:///... 或 sqlite+pysqlite:///... 解析为本地文件路径。"""
    cleaned = dsn
    for prefix in ("sqlite+pysqlite:///", "sqlite:///"):
        if cleaned.startswith(prefix):
            return unquote(cleaned[len(prefix) :])
    parsed = urlparse(cleaned)
    return unquote(parsed.path or "")


class ReadonlyDB:
    def __init__(self, project: ProjectConfig, dsn_overrides: dict[str, str] | None = None):
        self.project = project
        self.dsn_overrides: dict[str, str] = dict(dsn_overrides) if dsn_overrides else {}

    def _dsn(self, name: str) -> tuple[str, Any]:
        if name not in self.project.databases:
            raise KeyError(f"未登记的数据库 {name!r}，可用: {sorted(self.project.databases)}")
        cfg = self.project.databases[name]
        dsn = (self.dsn_overrides or {}).get(cfg.dsn_env) or os.environ.get(cfg.dsn_env, "")
        if not dsn and self.dsn_overrides:
            dsn = self.dsn_overrides.get(name, "")
        if not dsn:
            raise RuntimeError(f"数据库 {name} 的环境变量 {cfg.dsn_env} 未设置")
        return dsn, cfg

    def query(self, name: str, sql: str, params: tuple | list | dict | None = None) -> list[dict[str, Any]]:
        dsn, cfg = self._dsn(name)
        url = urlparse(dsn)
        scheme = (url.scheme or "").lower()

        if scheme.startswith("sqlite"):
            safe_sql = check_readonly_sql(sql, dialect="sqlite", max_rows=cfg.max_rows)
            db_path = _sqlite_path_from_dsn(dsn)
            if db_path and db_path != ":memory:":
                resolved = Path(db_path).expanduser().resolve()
                uri = f"file:{resolved}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=30.0)
            else:
                conn = sqlite3.connect(":memory:", timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA query_only = ON")
                cur = conn.cursor()
                if params is None:
                    cur.execute(safe_sql)
                else:
                    cur.execute(safe_sql, params)
                return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()

        dialect = "postgres" if scheme.startswith("postgres") else "mysql"
        safe_sql = check_readonly_sql(sql, dialect=dialect, max_rows=cfg.max_rows)
        if dialect == "mysql":
            import pymysql

            conn = pymysql.connect(
                host=url.hostname or "127.0.0.1",
                port=url.port or 3306,
                user=unquote(url.username or ""),
                password=unquote(url.password or ""),
                database=(url.path or "/").lstrip("/") or None,
                charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
                read_timeout=30,
                autocommit=True,
            )
            try:
                with conn.cursor() as cur:
                    cur.execute("SET SESSION TRANSACTION READ ONLY")
                    cur.execute(safe_sql, params)
                    return list(cur.fetchall())
            finally:
                conn.close()

        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(dsn, row_factory=dict_row, autocommit=False) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute(safe_sql, params)
                rows = list(cur.fetchall())
            conn.rollback()
            return rows

    def describe(self) -> list[dict[str, str]]:
        return [{"name": n, "description": c.description} for n, c in self.project.databases.items()]
