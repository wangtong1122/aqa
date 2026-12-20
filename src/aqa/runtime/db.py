"""只读数据库访问（脚本运行时与 Agent 的 MCP 工具共用）及账号会话互斥锁。

生产环境仅支持被测 MySQL 数据库（通过 `pymysql` + 会话级 `SET SESSION TRANSACTION READ ONLY`
+ `sqlglot` AST 只读守卫）；同时允许单元测试显式传入 `sqlite://` 连接串（以 `mode=ro` 与
`PRAGMA query_only = ON` 打开）以支持无库离线回归。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pymysql
from sqlalchemy.engine import make_url

from aqa.config import ProjectConfig
from aqa.guard.sql import check_readonly_sql

_ACTOR_LOCKS_GUARD = threading.Lock()
_ACTOR_LOCKS: dict[tuple[str, str], threading.RLock] = {}


@contextlib.contextmanager
def actor_session_lock(project_id: str, actor_alias: str | None = None) -> Iterator[None]:
    """按 `(project_id, actor_alias)` 串行化同一测试账号的会话操作，防止并发登录互踢 SSO Token。"""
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


def sqlite_path_from_dsn(dsn: str) -> str:
    """使用 `sqlalchemy.engine.make_url` 从 SQLite DSN 中解析本地文件路径。"""
    parsed = make_url(dsn)
    return parsed.database or ""


def open_readonly_sqlite(dsn: str, *, timeout: float = 30.0, must_exist: bool = False) -> sqlite3.Connection:
    """以只读 URI 模式打开 SQLite 连接（仅用于显式传入 `sqlite://` 的单元测试）。"""
    db_path = sqlite_path_from_dsn(dsn)
    if db_path and db_path != ":memory:":
        resolved = Path(db_path).expanduser().resolve()
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"SQLite 数据库文件不存在: {resolved}")
        conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(":memory:", timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


class ReadonlyDB:
    """协程安全的只读业务数据库查询封装（支持 `dsn_overrides` 避免修改全局 `os.environ`）。"""

    def __init__(self, project: ProjectConfig, dsn_overrides: dict[str, str] | None = None):
        self.project = project
        self.dsn_overrides: dict[str, str] = dict(dsn_overrides) if dsn_overrides else {}

    def _dsn(self, name: str) -> tuple[str, Any]:
        """解析数据库逻辑名对应的 DSN 与配置对象。"""
        if name not in self.project.databases:
            raise KeyError(f"未登记的数据库 {name!r}，可用: {sorted(self.project.databases)}")
        cfg = self.project.databases[name]
        dsn = self.dsn_overrides.get(cfg.dsn_env) or os.environ.get(cfg.dsn_env, "")
        if not dsn:
            dsn = self.dsn_overrides.get(name, "")
        if not dsn:
            raise RuntimeError(f"数据库 {name} 的环境变量 {cfg.dsn_env} 未设置")
        return dsn, cfg

    def query(self, name: str, sql: str, params: tuple | list | dict | None = None) -> list[dict[str, Any]]:
        """经 `sqlglot` 只读守卫校验后执行单条查询，返回字典行列表。"""
        dsn, cfg = self._dsn(name)
        parsed = make_url(dsn)
        driver = parsed.drivername.lower()

        if driver.startswith("sqlite"):
            safe_sql = check_readonly_sql(sql, dialect="sqlite", max_rows=cfg.max_rows)
            conn = open_readonly_sqlite(dsn, timeout=30.0)
            try:
                cur = conn.cursor()
                cur.execute(safe_sql) if params is None else cur.execute(safe_sql, params)
                return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()

        if not driver.startswith("mysql"):
            raise ValueError(
                f"被测只读数据库仅支持 MySQL，收到不支持的连接协议: {parsed.drivername!r}"
            )

        safe_sql = check_readonly_sql(sql, dialect="mysql", max_rows=cfg.max_rows)
        conn = pymysql.connect(
            host=parsed.host or "127.0.0.1",
            port=parsed.port or 3306,
            user=parsed.username or "",
            password=parsed.password or "",
            database=(parsed.database or "").lstrip("/") or None,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=10,
            read_timeout=30,
            autocommit=True,
        )
        try:
            with conn.cursor() as cur:
                # 叠加数据库会话级只读约束作为第二道防线
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute(safe_sql, params)
                return list(cur.fetchall())
        finally:
            conn.close()

    def describe(self) -> list[dict[str, str]]:
        """返回项目已登记只读数据库的公开名称与说明（不含 DSN 与密钥）。"""
        return [{"name": n, "description": c.description} for n, c in self.project.databases.items()]


@contextlib.contextmanager
def execution_accounts(project_id: str, aliases: list[str | None]) -> Iterator[None]:
    """先按统一顺序获取进程锁，再用一个独立的 MySQL 会话跨沙箱互斥。

    不占用平台的业务连接池。关闭专用连接会释放全部命名锁，包括中途只获取了一部分的场景。
    """
    import hashlib

    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    from aqa.db.session import database_url

    names = sorted({(actor or "").strip() for actor in aliases if isinstance(actor, str) or actor is None})
    with contextlib.ExitStack() as stack:
        for name in names:
            stack.enter_context(actor_session_lock(project_id, name))
        url = database_url() if os.getenv("AQA_DATABASE_HOST") or os.getenv("AQA_DATABASE_URL") else None
        if url and make_url(url).get_backend_name() == "mysql":
            engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 10})
            conn = stack.enter_context(engine.connect())
            for name in names:
                key = hashlib.sha256(f"aqa-actor/{project_id}/{name}".encode()).hexdigest()
                if conn.scalar(text("SELECT GET_LOCK(:key, 60)"), {"key":key}) != 1:
                    raise TimeoutError(f"等待测试账号 {name or '默认账号'} 超时，未执行任何业务操作")
        yield
