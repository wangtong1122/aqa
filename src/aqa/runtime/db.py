"""只读数据库访问（脚本运行时与 Agent 的 MCP 工具共用）。"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import unquote, urlparse

from aqa.config import ProjectConfig
from aqa.guard.sql import check_readonly_sql


class ReadonlyDB:
    def __init__(self, project: ProjectConfig):
        self.project = project

    def _dsn(self, name: str) -> tuple[str, Any]:
        if name not in self.project.databases:
            raise KeyError(f"未登记的数据库 {name!r}，可用: {sorted(self.project.databases)}")
        cfg = self.project.databases[name]
        dsn = os.environ.get(cfg.dsn_env, "")
        if not dsn:
            raise RuntimeError(f"数据库 {name} 的环境变量 {cfg.dsn_env} 未设置")
        return dsn, cfg

    def query(self, name: str, sql: str, params: tuple | list | dict | None = None) -> list[dict[str, Any]]:
        dsn, cfg = self._dsn(name)
        url = urlparse(dsn)
        dialect = "postgres" if url.scheme.startswith("postgres") else "mysql"
        safe_sql = check_readonly_sql(sql, dialect=dialect, max_rows=cfg.max_rows)
        if dialect == "mysql":
            import pymysql

            conn = pymysql.connect(
                host=url.hostname or "127.0.0.1", port=url.port or 3306, user=unquote(url.username or ""),
                password=unquote(url.password or ""), database=(url.path or "/").lstrip("/") or None,
                charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, read_timeout=30, autocommit=True,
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
