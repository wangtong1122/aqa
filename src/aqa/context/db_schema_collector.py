"""只读数据库深层画像采集器（Schema DDL / 脱敏样例 / 枚举分布 / 字典小表 / 账号数据映射 / 脏数据检测）。

特性：
- 兼容 MySQL、PostgreSQL（通过协程安全的 `ReadonlyDB(cfg, dsn_overrides=...)`）与本地只读 SQLite（`mode=ro`）；
- 缓存于 `workspace/context_cache/<project_id>/db/<db_name>/`，默认 TTL 1800s（`AQA_DB_SCHEMA_CACHE_TTL_S` 可配）；
- 严格脱敏敏感列（password/token/phone/id_card/email 等非空值统一掩码为 `***MASKED***`）；
- 自动生成 `README.md`、`meta.json`、`SUMMARY.md`、`tables/<table>.md`、`dictionaries/<table>.md`、`account_data_map.md`、`dirty_data_report.md`。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aqa.config import ProjectConfig, workspace_root
from aqa.runtime.db import ReadonlyDB, _sqlite_path_from_dsn

logger = logging.getLogger(__name__)

SENSITIVE_COL_RE = re.compile(
    r"(password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|salt|cookie|session|credential|id_?card|identity|bank_?card|cvv|mobile|phone|email)",
    re.IGNORECASE,
)

ENUM_COL_RE = re.compile(
    r"(status|state|type|kind|role|level|flag|stage|audit|phase)",
    re.IGNORECASE,
)

DICT_TABLE_RE = re.compile(
    r"(dict|role|perm|menu|config|enum)",
    re.IGNORECASE,
)

TEXT_COL_TYPE_RE = re.compile(r"(char|text|clob|string|varchar|nvarchar)", re.IGNORECASE)
TEXT_COL_NAME_RE = re.compile(r"(name|title|code|remark|desc|note|memo|summary|subject|label|content)", re.IGNORECASE)

DICT_MAX_ROWS = 1000
SAMPLE_ROWS_LIMIT = 10
ENUM_DISTINCT_LIMIT = 50
MAX_TABLES_FOR_DEEP_SCAN = 500


def _cache_ttl_s() -> int:
    try:
        return max(0, int(os.environ.get("AQA_DB_SCHEMA_CACHE_TTL_S", "1800")))
    except ValueError:
        return 1800


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]+", "_", (name or "").strip()).strip("_")
    return cleaned or "unnamed"


def _db_cache_dir(project_id: str, db_name: str) -> Path:
    return workspace_root() / "context_cache" / project_id / "db" / _safe_name(db_name)


def is_sensitive_column(col_name: str) -> bool:
    return bool(SENSITIVE_COL_RE.search(str(col_name or "")))


def mask_sensitive_row(row: dict[str, Any]) -> dict[str, Any]:
    """对匹配敏感列名正则的非空列值统一脱敏为 '***MASKED***'。"""
    out: dict[str, Any] = {}
    for k, v in row.items():
        if v is not None and is_sensitive_column(str(k)):
            out[k] = "***MASKED***"
        else:
            out[k] = v
    return out


def _fmt_cell(val: Any, max_len: int = 200) -> str:
    if val is None:
        return "NULL"
    s = str(val).replace("\r", " ").replace("\n", " ").replace("|", "\\|")
    if len(s) > max_len:
        return s[:max_len] + "…"
    return s


def _md_table_from_rows(rows: list[dict[str, Any]], columns: list[str] | None = None) -> str:
    if not rows:
        return "_（无记录）_"
    cols = columns or list(rows[0].keys())
    header = "| " + " | ".join(_fmt_cell(c, 80) for c in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    lines = [header, sep]
    for r in rows:
        lines.append("| " + " | ".join(_fmt_cell(r.get(c)) for c in cols) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------- 多方言只读适配器


class _BaseDBAdapter:
    dialect: str = "sqlite"

    def close(self) -> None:
        return None

    def quote(self, ident: str) -> str:
        return '"' + ident.replace('"', '""') + '"'

    def list_relations(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_columns(self, table: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_foreign_keys(self, table: str) -> list[dict[str, str]]:
        raise NotImplementedError

    def get_ddl(self, table: str, kind: str, cols: list[dict[str, Any]], fks: list[dict[str, str]]) -> str:
        return _synthesize_ddl(table, cols, fks)

    def count_rows(self, table: str) -> int:
        raise NotImplementedError

    def sample_rows(self, table: str, limit: int = SAMPLE_ROWS_LIMIT) -> list[dict[str, Any]]:
        raise NotImplementedError

    def distinct_distribution(self, table: str, column: str, limit: int = ENUM_DISTINCT_LIMIT) -> list[tuple[Any, int]]:
        raise NotImplementedError

    def dump_table_rows(self, table: str, limit: int = DICT_MAX_ROWS) -> list[dict[str, Any]]:
        return self.sample_rows(table, limit=limit)

    def group_counts(self, table: str, column: str, limit: int = 100) -> list[tuple[Any, int]]:
        return self.distinct_distribution(table, column, limit=limit)

    def sample_pks_for_value(self, table: str, column: str, pk_col: str, val: Any, limit: int = 5) -> list[Any]:
        raise NotImplementedError

    def count_prefix_matches(
        self, table: str, column: str, pk_col: str | None, prefix: str
    ) -> tuple[int, list[dict[str, Any]]]:
        raise NotImplementedError


def _synthesize_ddl(table: str, cols: list[dict[str, Any]], fks: list[dict[str, str]]) -> str:
    col_defs: list[str] = []
    pks = [c["name"] for c in cols if c.get("is_pk")]
    for c in cols:
        null_s = "" if c.get("nullable", True) else " NOT NULL"
        dflt = f" DEFAULT {c['default']}" if c.get("default") not in (None, "") else ""
        col_defs.append(f"  {c['name']} {c.get('type') or 'TEXT'}{null_s}{dflt}")
    if pks:
        col_defs.append(f"  PRIMARY KEY ({', '.join(pks)})")
    for fk in fks:
        col_defs.append(f"  FOREIGN KEY ({fk['column']}) REFERENCES {fk['ref_table']}({fk['ref_column']})")
    return f"CREATE TABLE {table} (\n" + ",\n".join(col_defs) + "\n);"


class _SQLiteAdapter(_BaseDBAdapter):
    dialect = "sqlite"

    def __init__(self, dsn: str) -> None:
        db_path = _sqlite_path_from_dsn(dsn)
        if db_path and db_path != ":memory:":
            resolved = Path(db_path).expanduser().resolve()
            if not resolved.exists():
                raise FileNotFoundError(f"SQLite 数据库文件不存在: {resolved}")
            self.conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=15.0)
        else:
            self.conn = sqlite3.connect(":memory:", timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA query_only = ON")

    def close(self) -> None:
        self.conn.close()

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.conn.cursor()
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def list_relations(self) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name"
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            name = str(r["name"])
            kind = "view" if str(r["type"]).lower() == "view" else "table"
            try:
                cnt = self.count_rows(name)
            except Exception:  # noqa: BLE001
                cnt = 0
            out.append(
                {
                    "name": name,
                    "kind": kind,
                    "approx_rows": cnt,
                    "comment": "",
                    "ddl": str(r.get("sql") or ""),
                }
            )
        return out

    def list_columns(self, table: str) -> list[dict[str, Any]]:
        rows = self._query(f"PRAGMA table_info({self.quote(table)})")
        return [
            {
                "name": str(r["name"]),
                "type": str(r.get("type") or "TEXT"),
                "nullable": not bool(r.get("notnull")),
                "is_pk": bool(r.get("pk")),
                "default": r.get("dflt_value"),
                "comment": "",
            }
            for r in rows
        ]

    def list_foreign_keys(self, table: str) -> list[dict[str, str]]:
        rows = self._query(f"PRAGMA foreign_key_list({self.quote(table)})")
        return [
            {
                "column": str(r["from"]),
                "ref_table": str(r["table"]),
                "ref_column": str(r["to"] or "id"),
            }
            for r in rows
        ]

    def get_ddl(self, table: str, kind: str, cols: list[dict[str, Any]], fks: list[dict[str, str]]) -> str:
        rows = self._query("SELECT sql FROM sqlite_master WHERE name = ? LIMIT 1", (table,))
        if rows and rows[0].get("sql"):
            return str(rows[0]["sql"]).strip() + ";"
        return _synthesize_ddl(table, cols, fks)

    def count_rows(self, table: str) -> int:
        rows = self._query(f"SELECT COUNT(*) AS cnt FROM {self.quote(table)}")
        return int(rows[0]["cnt"]) if rows else 0

    def sample_rows(self, table: str, limit: int = SAMPLE_ROWS_LIMIT) -> list[dict[str, Any]]:
        return self._query(f"SELECT * FROM {self.quote(table)} LIMIT {int(limit)}")

    def distinct_distribution(self, table: str, column: str, limit: int = ENUM_DISTINCT_LIMIT) -> list[tuple[Any, int]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        rows = self._query(
            f"SELECT {q_col} AS val, COUNT(*) AS cnt FROM {q_tbl} GROUP BY {q_col} ORDER BY cnt DESC LIMIT {int(limit)}"
        )
        return [(r["val"], int(r["cnt"])) for r in rows]

    def sample_pks_for_value(self, table: str, column: str, pk_col: str, val: Any, limit: int = 5) -> list[Any]:
        q_tbl, q_col, q_pk = self.quote(table), self.quote(column), self.quote(pk_col)
        rows = self._query(
            f"SELECT {q_pk} AS pk FROM {q_tbl} WHERE CAST({q_col} AS TEXT) = ? LIMIT {int(limit)}",
            (str(val),),
        )
        return [r["pk"] for r in rows]

    def count_prefix_matches(
        self, table: str, column: str, pk_col: str | None, prefix: str
    ) -> tuple[int, list[dict[str, Any]]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        pattern = f"{prefix}%"
        cnt_rows = self._query(f"SELECT COUNT(*) AS cnt FROM {q_tbl} WHERE {q_col} LIKE ?", (pattern,))
        cnt = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
        samples: list[dict[str, Any]] = []
        if cnt > 0:
            sel = f"{self.quote(pk_col)}, {q_col}" if pk_col and pk_col != column else q_col
            samples = self._query(f"SELECT {sel} FROM {q_tbl} WHERE {q_col} LIKE ? LIMIT 10", (pattern,))
        return cnt, samples


class _MySQLAdapter(_BaseDBAdapter):
    dialect = "mysql"

    def __init__(self, rdb: ReadonlyDB, db_name: str) -> None:
        self.rdb = rdb
        self.db_name = db_name
        self._cols_cache: dict[str, list[dict[str, Any]]] | None = None
        self._fks_cache: dict[str, list[dict[str, str]]] | None = None

    def quote(self, ident: str) -> str:
        return "`" + ident.replace("`", "``") + "`"

    def _query(self, sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        return self.rdb.query(self.db_name, sql, params)

    def list_relations(self) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT TABLE_NAME, TABLE_TYPE, COALESCE(TABLE_ROWS, 0) AS TABLE_ROWS, "
            "COALESCE(TABLE_COMMENT, '') AS TABLE_COMMENT "
            "FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
            "ORDER BY TABLE_TYPE, TABLE_NAME LIMIT 1000"
        )
        return [
            {
                "name": str(r["TABLE_NAME"]),
                "kind": "view" if "VIEW" in str(r.get("TABLE_TYPE", "")).upper() else "table",
                "approx_rows": int(r.get("TABLE_ROWS") or 0),
                "comment": str(r.get("TABLE_COMMENT") or ""),
                "ddl": "",
            }
            for r in rows
        ]

    def _ensure_columns(self) -> None:
        if self._cols_cache is not None:
            return
        rows = self._query(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_DEFAULT, "
            "COALESCE(COLUMN_COMMENT, '') AS COLUMN_COMMENT "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION LIMIT 25000"
        )
        by_tbl: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_tbl.setdefault(str(r["TABLE_NAME"]), []).append(
                {
                    "name": str(r["COLUMN_NAME"]),
                    "type": str(r.get("COLUMN_TYPE") or ""),
                    "nullable": str(r.get("IS_NULLABLE", "YES")).upper() == "YES",
                    "is_pk": str(r.get("COLUMN_KEY", "")).upper() == "PRI",
                    "default": r.get("COLUMN_DEFAULT"),
                    "comment": str(r.get("COLUMN_COMMENT") or ""),
                }
            )
        self._cols_cache = by_tbl

    def list_columns(self, table: str) -> list[dict[str, Any]]:
        self._ensure_columns()
        assert self._cols_cache is not None
        return list(self._cols_cache.get(table, []))

    def list_foreign_keys(self, table: str) -> list[dict[str, str]]:
        if self._fks_cache is None:
            rows = self._query(
                "SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
                "FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL LIMIT 5000"
            )
            by_tbl: dict[str, list[dict[str, str]]] = {}
            for r in rows:
                by_tbl.setdefault(str(r["TABLE_NAME"]), []).append(
                    {
                        "column": str(r["COLUMN_NAME"]),
                        "ref_table": str(r["REFERENCED_TABLE_NAME"]),
                        "ref_column": str(r["REFERENCED_COLUMN_NAME"]),
                    }
                )
            self._fks_cache = by_tbl
        return list(self._fks_cache.get(table, []))

    def get_ddl(self, table: str, kind: str, cols: list[dict[str, Any]], fks: list[dict[str, str]]) -> str:
        try:
            rows = self._query(f"SHOW CREATE TABLE {self.quote(table)}")
            if rows:
                for k in ("Create Table", "Create View"):
                    if k in rows[0] and rows[0][k]:
                        return str(rows[0][k])
        except Exception as exc:  # noqa: BLE001
            logger.debug("SHOW CREATE TABLE failed for %s: %s", table, exc)
        return _synthesize_ddl(table, cols, fks)

    def count_rows(self, table: str) -> int:
        rows = self._query(f"SELECT COUNT(*) AS cnt FROM {self.quote(table)} LIMIT 1")
        return int(rows[0]["cnt"]) if rows else 0

    def sample_rows(self, table: str, limit: int = SAMPLE_ROWS_LIMIT) -> list[dict[str, Any]]:
        return self._query(f"SELECT * FROM {self.quote(table)} LIMIT {int(limit)}")

    def distinct_distribution(self, table: str, column: str, limit: int = ENUM_DISTINCT_LIMIT) -> list[tuple[Any, int]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        rows = self._query(
            f"SELECT {q_col} AS val, COUNT(*) AS cnt FROM {q_tbl} GROUP BY {q_col} ORDER BY cnt DESC LIMIT {int(limit)}"
        )
        return [(r["val"], int(r["cnt"])) for r in rows]

    def _lit(self, value: Any) -> str:
        s = str(value).replace("\\", "\\\\").replace("'", "''").replace("\x00", "").replace(";", "")
        return f"'{s}'"

    def sample_pks_for_value(self, table: str, column: str, pk_col: str, val: Any, limit: int = 5) -> list[Any]:
        q_tbl, q_col, q_pk = self.quote(table), self.quote(column), self.quote(pk_col)
        rows = self._query(
            f"SELECT {q_pk} AS pk FROM {q_tbl} WHERE CAST({q_col} AS CHAR) = {self._lit(val)} LIMIT {int(limit)}"
        )
        return [r["pk"] for r in rows]

    def count_prefix_matches(
        self, table: str, column: str, pk_col: str | None, prefix: str
    ) -> tuple[int, list[dict[str, Any]]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        lit_pat = self._lit(f"{prefix}%")
        cnt_rows = self._query(f"SELECT COUNT(*) AS cnt FROM {q_tbl} WHERE {q_col} LIKE {lit_pat} LIMIT 1")
        cnt = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
        samples: list[dict[str, Any]] = []
        if cnt > 0:
            sel = f"{self.quote(pk_col)}, {q_col}" if pk_col and pk_col != column else q_col
            samples = self._query(f"SELECT {sel} FROM {q_tbl} WHERE {q_col} LIKE {lit_pat} LIMIT 10")
        return cnt, samples


class _PostgresAdapter(_BaseDBAdapter):
    dialect = "postgres"

    def __init__(self, rdb: ReadonlyDB, db_name: str) -> None:
        self.rdb = rdb
        self.db_name = db_name
        self._cols_cache: dict[str, list[dict[str, Any]]] | None = None
        self._fks_cache: dict[str, list[dict[str, str]]] | None = None

    def _query(self, sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        return self.rdb.query(self.db_name, sql, params)

    def list_relations(self) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT c.relname AS table_name, "
            "CASE WHEN c.relkind IN ('v', 'm') THEN 'view' ELSE 'table' END AS table_kind, "
            "COALESCE(s.n_live_tup, 0) AS approx_rows, "
            "COALESCE(obj_description(c.oid), '') AS table_comment "
            "FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'v', 'm') "
            "ORDER BY table_kind, c.relname LIMIT 1000"
        )
        return [
            {
                "name": str(r["table_name"]),
                "kind": str(r["table_kind"]),
                "approx_rows": int(r.get("approx_rows") or 0),
                "comment": str(r.get("table_comment") or ""),
                "ddl": "",
            }
            for r in rows
        ]

    def _ensure_columns(self) -> None:
        if self._cols_cache is not None:
            return
        pk_rows = self._query(
            "SELECT kcu.table_name, kcu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
            "WHERE tc.table_schema = current_schema() AND tc.constraint_type = 'PRIMARY KEY' LIMIT 10000"
        )
        pks: set[tuple[str, str]] = {(str(r["table_name"]), str(r["column_name"])) for r in pk_rows}

        rows = self._query(
            "SELECT c.relname AS table_name, a.attname AS column_name, "
            "pg_catalog.format_type(a.atttypid, a.atttypmod) AS column_type, "
            "NOT a.attnotnull AS is_nullable, "
            "COALESCE(pg_get_expr(ad.adbin, ad.adrelid), '') AS column_default, "
            "COALESCE(col_description(c.oid, a.attnum), '') AS column_comment "
            "FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'v', 'm') "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY c.relname, a.attnum LIMIT 25000"
        )
        by_tbl: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            tname = str(r["table_name"])
            cname = str(r["column_name"])
            by_tbl.setdefault(tname, []).append(
                {
                    "name": cname,
                    "type": str(r.get("column_type") or ""),
                    "nullable": bool(r.get("is_nullable", True)),
                    "is_pk": (tname, cname) in pks,
                    "default": r.get("column_default") or None,
                    "comment": str(r.get("column_comment") or ""),
                }
            )
        self._cols_cache = by_tbl

    def list_columns(self, table: str) -> list[dict[str, Any]]:
        self._ensure_columns()
        assert self._cols_cache is not None
        return list(self._cols_cache.get(table, []))

    def list_foreign_keys(self, table: str) -> list[dict[str, str]]:
        if self._fks_cache is None:
            rows = self._query(
                "SELECT kcu.table_name, kcu.column_name, ccu.table_name AS ref_table, ccu.column_name AS ref_column "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
                "JOIN information_schema.constraint_column_usage ccu "
                "  ON ccu.constraint_name = tc.constraint_name AND ccu.table_schema = tc.table_schema "
                "WHERE tc.table_schema = current_schema() AND tc.constraint_type = 'FOREIGN KEY' LIMIT 5000"
            )
            by_tbl: dict[str, list[dict[str, str]]] = {}
            for r in rows:
                by_tbl.setdefault(str(r["table_name"]), []).append(
                    {
                        "column": str(r["column_name"]),
                        "ref_table": str(r["ref_table"]),
                        "ref_column": str(r["ref_column"]),
                    }
                )
            self._fks_cache = by_tbl
        return list(self._fks_cache.get(table, []))

    def get_ddl(self, table: str, kind: str, cols: list[dict[str, Any]], fks: list[dict[str, str]]) -> str:
        if kind == "view":
            try:
                rows = self._query("SELECT pg_get_viewdef(%s::regclass, true) AS vdef LIMIT 1", (table,))
                if rows and rows[0].get("vdef"):
                    return f"CREATE VIEW {table} AS\n{rows[0]['vdef']};"
            except Exception as exc:  # noqa: BLE001
                logger.debug("pg_get_viewdef failed for %s: %s", table, exc)
        return _synthesize_ddl(table, cols, fks)

    def count_rows(self, table: str) -> int:
        rows = self._query(f"SELECT COUNT(*) AS cnt FROM {self.quote(table)} LIMIT 1")
        return int(rows[0]["cnt"]) if rows else 0

    def sample_rows(self, table: str, limit: int = SAMPLE_ROWS_LIMIT) -> list[dict[str, Any]]:
        return self._query(f"SELECT * FROM {self.quote(table)} LIMIT {int(limit)}")

    def distinct_distribution(self, table: str, column: str, limit: int = ENUM_DISTINCT_LIMIT) -> list[tuple[Any, int]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        rows = self._query(
            f"SELECT {q_col} AS val, COUNT(*) AS cnt FROM {q_tbl} GROUP BY {q_col} ORDER BY cnt DESC LIMIT {int(limit)}"
        )
        return [(r["val"], int(r["cnt"])) for r in rows]

    def sample_pks_for_value(self, table: str, column: str, pk_col: str, val: Any, limit: int = 5) -> list[Any]:
        q_tbl, q_col, q_pk = self.quote(table), self.quote(column), self.quote(pk_col)
        rows = self._query(
            f"SELECT {q_pk} AS pk FROM {q_tbl} WHERE CAST({q_col} AS TEXT) = %s LIMIT {int(limit)}",
            (str(val),),
        )
        return [r["pk"] for r in rows]

    def count_prefix_matches(
        self, table: str, column: str, pk_col: str | None, prefix: str
    ) -> tuple[int, list[dict[str, Any]]]:
        q_tbl, q_col = self.quote(table), self.quote(column)
        pattern = f"{prefix}%"
        cnt_rows = self._query(f"SELECT COUNT(*) AS cnt FROM {q_tbl} WHERE {q_col} LIKE %s LIMIT 1", (pattern,))
        cnt = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
        samples: list[dict[str, Any]] = []
        if cnt > 0:
            sel = f"{self.quote(pk_col)}, {q_col}" if pk_col and pk_col != column else q_col
            samples = self._query(f"SELECT {sel} FROM {q_tbl} WHERE {q_col} LIKE %s LIMIT 10", (pattern,))
        return cnt, samples


def _open_adapter(cfg: ProjectConfig, db_name: str, dsn_overrides: dict[str, str] | None) -> _BaseDBAdapter:
    rdb = ReadonlyDB(cfg, dsn_overrides=dsn_overrides)
    dsn, _ = rdb._dsn(db_name)
    scheme = (urlparse(dsn).scheme or "").lower()
    if scheme.startswith("sqlite"):
        return _SQLiteAdapter(dsn)
    if scheme.startswith("postgres"):
        return _PostgresAdapter(rdb, db_name)
    return _MySQLAdapter(rdb, db_name)


# ---------------------------------------------------------------- 账号数据归属与脏数据采集


def _build_account_attr_index(cfg: ProjectConfig) -> dict[str, list[tuple[str, str, str]]]:
    """构建 `字段名(小写) -> [(account_alias, role, attr_value_str), ...]` 索引（严格只使用公开属性）。"""
    col_map: dict[str, list[tuple[str, str, str]]] = {}

    def _add(col_key: str, alias: str, role: str, val: Any) -> None:
        if val is None or isinstance(val, (dict, list, bool)):
            return
        sval = str(val).strip()
        if not sval:
            return
        k = col_key.lower().strip()
        if not k or is_sensitive_column(k):
            return
        col_map.setdefault(k, []).append((alias, role, sval))

    for acc in cfg.accounts:
        attrs = acc.attributes or {}
        if acc.role:
            _add("role", acc.alias, acc.role, acc.role)
            _add("role_code", acc.alias, acc.role, acc.role)
        for k, v in attrs.items():
            kl = k.lower().strip()
            _add(kl, acc.alias, acc.role, v)
            # 常见业务列名别名扩展
            if kl == "dept_id":
                _add("department_id", acc.alias, acc.role, v)
            elif kl == "department_id":
                _add("dept_id", acc.alias, acc.role, v)
            elif kl == "user_id":
                for alias_col in ("owner_id", "creator_id", "created_by_id", "uid"):
                    _add(alias_col, acc.alias, acc.role, v)
            elif kl == "username":
                for alias_col in ("created_by", "creator", "owner", "account"):
                    _add(alias_col, acc.alias, acc.role, v)
            elif kl == "tenant_id":
                _add("org_id", acc.alias, acc.role, v)
    return col_map


def _sync_dir(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for sub in ("tables", "dictionaries"):
        old = dst / sub
        if old.exists():
            shutil.rmtree(old)
    shutil.copytree(src, dst, dirs_exist_ok=True)


def _write_error_artifacts(target_dir: Path, db_name: str, description: str, err: str) -> dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(UTC).isoformat()
    meta: dict[str, Any] = {
        "name": db_name,
        "dialect": "unknown",
        "description": description,
        "collected_at": now_iso,
        "collected_ts": time.time(),
        "ttl_seconds": _cache_ttl_s(),
        "tables_count": 0,
        "views_count": 0,
        "dictionaries_count": 0,
        "dirty_rows_total": 0,
        "tables": [],
        "foreign_keys_count": 0,
        "foreign_keys": [],
        "dictionary_tables": [],
        "dirty_tables": [],
        "account_matches_count": 0,
        "error": err,
    }
    (target_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (target_dir / "README.md").write_text(
        f"# 数据库画像：{db_name}\n\n> 采集失败：{err}\n", encoding="utf-8"
    )
    (target_dir / "SUMMARY.md").write_text(
        f"# 数据库表清单：{db_name}\n\n> 采集失败：{err}\n", encoding="utf-8"
    )
    (target_dir / "account_data_map.md").write_text(
        f"# 测试账号数据归属画像：{db_name}\n\n> 采集失败：{err}\n", encoding="utf-8"
    )
    (target_dir / "dirty_data_report.md").write_text(
        f"# 残留测试数据报告：{db_name}\n\n> 采集失败：{err}\n", encoding="utf-8"
    )
    return meta


# ---------------------------------------------------------------- 公共采集入口


def collect_database_schema(
    cfg: ProjectConfig,
    db_name: str,
    dsn_overrides: dict[str, str] | None = None,
    out_dir: Path | None = None,
    project_id: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """采集单个只读数据库的深层画像（支持 30 分钟持久化缓存与敏感列自动脱敏）。"""
    pid = project_id or cfg.id
    ttl = _cache_ttl_s()
    cache_dir = _db_cache_dir(pid, db_name)
    target_out = Path(out_dir) if out_dir is not None else cache_dir
    db_cfg = cfg.databases.get(db_name)
    desc = db_cfg.description if db_cfg else ""

    # 1. 尝试命中缓存
    cache_meta_path = cache_dir / "meta.json"
    if not force_refresh and cache_meta_path.exists():
        try:
            cached_meta = json.loads(cache_meta_path.read_text(encoding="utf-8"))
            collected_ts = float(cached_meta.get("collected_ts") or 0)
            if not cached_meta.get("error") and (time.time() - collected_ts) < ttl:
                _sync_dir(cache_dir, target_out)
                return {**cached_meta, "cache_hit": True, "out_dir": str(target_out)}
        except Exception as exc:  # noqa: BLE001
            logger.debug("ignore stale/corrupt db cache for %s: %s", db_name, exc)

    # 2. 实际只读采集到 cache_dir
    try:
        adapter = _open_adapter(cfg, db_name, dsn_overrides)
    except Exception as exc:  # noqa: BLE001
        err_meta = _write_error_artifacts(cache_dir, db_name, desc, f"{type(exc).__name__}: {exc}")
        _sync_dir(cache_dir, target_out)
        return {**err_meta, "cache_hit": False, "out_dir": str(target_out)}

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tables_dir = cache_dir / "tables"
        dicts_dir = cache_dir / "dictionaries"
        if tables_dir.exists():
            shutil.rmtree(tables_dir)
        if dicts_dir.exists():
            shutil.rmtree(dicts_dir)
        tables_dir.mkdir(parents=True, exist_ok=True)
        dicts_dir.mkdir(parents=True, exist_ok=True)

        relations = adapter.list_relations()
        base_tables = [r for r in relations if r["kind"] == "table"]
        views = [r for r in relations if r["kind"] == "view"]

        summary_rows: list[str] = []
        fk_topology: list[str] = []
        fk_edges: list[dict[str, str]] = []
        dictionary_tables: list[str] = []
        dirty_tables: list[dict[str, Any]] = []
        dirty_total = 0

        account_attr_index = _build_account_attr_index(cfg)
        account_ownership_rows: list[dict[str, Any]] = []
        cross_target_rows: list[dict[str, Any]] = []

        data_prefix = cfg.environment.data_prefix or "[AQA-TEST]"

        for idx, rel in enumerate(relations):
            tname = rel["name"]
            kind = rel["kind"]
            comment = rel.get("comment") or ""
            cols = adapter.list_columns(tname)
            fks = adapter.list_foreign_keys(tname)
            pks = [c["name"] for c in cols if c.get("is_pk")]
            pk_col = pks[0] if pks else (cols[0]["name"] if cols else None)

            approx_rows = int(rel.get("approx_rows") or 0)
            if kind == "table" and adapter.dialect != "sqlite" and approx_rows == 0 and idx < MAX_TABLES_FOR_DEEP_SCAN:
                try:
                    approx_rows = adapter.count_rows(tname)
                except Exception:  # noqa: BLE001
                    approx_rows = 0

            fk_str = ", ".join(f"{fk['column']}→{fk['ref_table']}.{fk['ref_column']}" for fk in fks) or "-"
            for fk in fks:
                fk_topology.append(f"- `{tname}.{fk['column']}` → `{fk['ref_table']}.{fk['ref_column']}`")
                fk_edges.append(
                    {
                        "table": tname,
                        "column": fk["column"],
                        "ref_table": fk["ref_table"],
                        "ref_column": fk["ref_column"],
                    }
                )

            summary_rows.append(
                f"| `{tname}` | {kind} | {approx_rows} | {', '.join(pks) or '-'} | "
                f"{_fmt_cell(fk_str, 240)} | {_fmt_cell(comment or '-', 120)} |"
            )

            # 表详情页 tables/<table_name>.md
            ddl = rel.get("ddl") or adapter.get_ddl(tname, kind, cols, fks)
            raw_samples: list[dict[str, Any]] = []
            try:
                raw_samples = adapter.sample_rows(tname, limit=SAMPLE_ROWS_LIMIT)
            except Exception:  # noqa: BLE001
                raw_samples = []
            masked_samples = [mask_sensitive_row(r) for r in raw_samples]

            tbl_lines: list[str] = [
                f"# {'视图' if kind == 'view' else '数据表'}：`{tname}`\n",
                f"- 所属库：`{db_name}`（方言：`{adapter.dialect}`）",
                f"- 类型：{kind} | 近似行数：{approx_rows}",
            ]
            if comment:
                tbl_lines.append(f"- 注释：{comment}")
            tbl_lines.append("\n## 字段定义\n")
            tbl_lines.append("| 字段名 | 类型 | 可空 | 主键 | 默认值 | 注释 | 脱敏标记 |")
            tbl_lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for c in cols:
                sens = "SENSITIVE" if is_sensitive_column(c["name"]) else "-"
                tbl_lines.append(
                    f"| `{c['name']}` | `{_fmt_cell(c['type'], 50)}` | "
                    f"{'YES' if c.get('nullable', True) else 'NO'} | "
                    f"{'PK' if c.get('is_pk') else '-'} | "
                    f"{_fmt_cell(c.get('default'), 40)} | "
                    f"{_fmt_cell(c.get('comment') or '-', 80)} | {sens} |"
                )

            if fks:
                tbl_lines.append("\n## 外键关联\n")
                for fk in fks:
                    tbl_lines.append(f"- `{fk['column']}` → `{fk['ref_table']}.{fk['ref_column']}`")

            tbl_lines.append(f"\n## DDL\n\n```sql\n{ddl}\n```")
            tbl_lines.append(f"\n## 脱敏样例记录（最多 {SAMPLE_ROWS_LIMIT} 行）\n")
            tbl_lines.append(_md_table_from_rows(masked_samples, [c["name"] for c in cols] if cols else None))

            # 状态 / 类型 / 枚举列 DISTINCT 分布统计
            if kind == "table" and idx < MAX_TABLES_FOR_DEEP_SCAN:
                enum_cols = [
                    c
                    for c in cols
                    if not is_sensitive_column(c["name"])
                    and (
                        ENUM_COL_RE.search(c["name"])
                        or ENUM_COL_RE.search(c.get("comment") or "")
                        or "enum" in (c.get("type") or "").lower()
                        or "bool" in (c.get("type") or "").lower()
                    )
                ]
                if enum_cols:
                    dist_sections: list[str] = []
                    for ec in enum_cols[:24]:
                        try:
                            dist = adapter.distinct_distribution(tname, ec["name"], limit=ENUM_DISTINCT_LIMIT)
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("distinct_distribution failed for %s.%s: %s", tname, ec["name"], exc)
                            continue
                        if not dist:
                            continue
                        total_c = sum(cnt for _, cnt in dist) or 1
                        null_c = sum(cnt for val, cnt in dist if val is None)
                        null_rate = f"{(null_c / total_c) * 100:.1f}%"
                        dlines = [
                            f"### 列 `{ec['name']}`（空值率 {null_rate}，前 {len(dist)} 个离散值）\n",
                            "| 值 | 行数 | 占比 |",
                            "| --- | --- | --- |",
                        ]
                        for val, cnt in dist:
                            dlines.append(f"| `{_fmt_cell(val, 60)}` | {cnt} | {(cnt / total_c) * 100:.1f}% |")
                        dist_sections.append("\n".join(dlines))
                    if dist_sections:
                        tbl_lines.append("\n## 状态 / 枚举列 DISTINCT 分布统计\n")
                        tbl_lines.extend(dist_sections)

            safe_tbl_file = _safe_name(tname) + ".md"
            (tables_dir / safe_tbl_file).write_text("\n".join(tbl_lines) + "\n", encoding="utf-8")

            # 字典 / 角色 / 权限 / 菜单 / 配置小表全量脱敏快照 (<= 500 行)
            if kind == "table" and DICT_TABLE_RE.search(tname) and approx_rows <= DICT_MAX_ROWS:
                try:
                    exact_cnt = adapter.count_rows(tname) if approx_rows == 0 else approx_rows
                    if exact_cnt <= DICT_MAX_ROWS:
                        full_rows = [mask_sensitive_row(r) for r in adapter.dump_table_rows(tname, limit=DICT_MAX_ROWS)]
                        dictionary_tables.append(tname)
                        dict_md = (
                            f"# 字典/配置表全量脱敏快照：`{tname}`（共 {len(full_rows)} 行）\n\n"
                            f"{_md_table_from_rows(full_rows, [c['name'] for c in cols] if cols else None)}\n"
                        )
                        (dicts_dir / safe_tbl_file).write_text(dict_md, encoding="utf-8")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("dictionary dump failed for %s: %s", tname, exc)

            # 账号数据归属相关性扫描（仅针对真实业务表）
            if kind == "table" and account_attr_index and idx < MAX_TABLES_FOR_DEEP_SCAN:
                for c in cols:
                    cname_low = c["name"].lower()
                    if cname_low not in account_attr_index or is_sensitive_column(c["name"]):
                        continue
                    matched_accounts = account_attr_index[cname_low]
                    try:
                        grp = adapter.group_counts(tname, c["name"], limit=100)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("group_counts failed for %s.%s: %s", tname, c["name"], exc)
                        continue
                    if not grp:
                        continue
                    count_by_val = {str(v): cnt for v, cnt in grp if v is not None}
                    acc_vals_seen: set[str] = set()
                    for alias, role, aval in matched_accounts:
                        acc_vals_seen.add(aval)
                        cnt = count_by_val.get(aval, 0)
                        sample_ids: list[Any] = []
                        if cnt > 0 and pk_col:
                            try:
                                sample_ids = adapter.sample_pks_for_value(tname, c["name"], pk_col, aval, limit=5)
                            except Exception:  # noqa: BLE001
                                sample_ids = []
                        account_ownership_rows.append(
                            {
                                "account": alias,
                                "role": role,
                                "table": tname,
                                "column": c["name"],
                                "match_value": aval,
                                "row_count": cnt,
                                "sample_ids": sample_ids,
                            }
                        )
                    # 记录跨部门/跨租户/跨账号对比靶标
                    distinct_non_null = [(str(v), cnt) for v, cnt in grp if v is not None and cnt > 0]
                    if len(distinct_non_null) >= 2 and pk_col:
                        for alias, _role, aval in matched_accounts:
                            other_targets: list[str] = []
                            for ov, ocnt in distinct_non_null:
                                if ov == aval:
                                    continue
                                try:
                                    oids = adapter.sample_pks_for_value(tname, c["name"], pk_col, ov, limit=3)
                                except Exception:  # noqa: BLE001
                                    oids = []
                                other_targets.append(f"{c['name']}={ov} (count={ocnt}, {pk_col}={oids})")
                                if len(other_targets) >= 5:
                                    break
                            if other_targets:
                                cross_target_rows.append(
                                    {
                                        "account": alias,
                                        "own_scope": f"{c['name']}={aval}",
                                        "table": tname,
                                        "cross_targets": "; ".join(other_targets),
                                    }
                                )

            # [AQA-TEST] 残留脏数据检测
            if kind == "table" and data_prefix and idx < MAX_TABLES_FOR_DEEP_SCAN:
                text_cols = [
                    c
                    for c in cols
                    if not is_sensitive_column(c["name"])
                    and (TEXT_COL_TYPE_RE.search(c.get("type") or "") or TEXT_COL_NAME_RE.search(c["name"]))
                ]
                for tc in text_cols[:20]:
                    try:
                        mcnt, msamples = adapter.count_prefix_matches(tname, tc["name"], pk_col, data_prefix)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("count_prefix_matches failed for %s.%s: %s", tname, tc["name"], exc)
                        continue
                    if mcnt > 0:
                        dirty_total += mcnt
                        dirty_tables.append(
                            {
                                "table": tname,
                                "column": tc["name"],
                                "dirty_rows": mcnt,
                                "samples": [mask_sensitive_row(s) for s in msamples[:10]],
                            }
                        )

        # 3. 写入汇总文件：SUMMARY.md / account_data_map.md / dirty_data_report.md / README.md / meta.json
        summary_md_lines = [
            f"# 数据库表与视图全景清单：`{db_name}`\n",
            f"- 方言：`{adapter.dialect}` | 基础表：**{len(base_tables)}** | 视图：**{len(views)}** | 字典快照：**{len(dictionary_tables)}**\n",
            "| 表/视图名 | 类型 | 近似行数 | 主键 | 外键关联 | 注释 |",
            "| --- | --- | --- | --- | --- | --- |",
            *summary_rows,
        ]
        if fk_topology:
            summary_md_lines += ["\n## 主外键关系拓扑\n", *fk_topology]
        (cache_dir / "SUMMARY.md").write_text("\n".join(summary_md_lines) + "\n", encoding="utf-8")

        # account_data_map.md
        adm_lines = [
            f"# 测试账号数据归属与越权靶标画像：`{db_name}`\n",
            "> 本文件仅基于测试账号公开属性（`attributes` / `role`）统计库中数据归属，不含任何密钥或凭证。\n",
        ]
        if cfg.accounts:
            adm_lines.append("## 已登记测试账号公开属性\n")
            adm_lines.append("| 别名 | 角色 | 适用端 | 公开属性 |")
            adm_lines.append("| --- | --- | --- | --- |")
            for acc in cfg.accounts:
                adm_lines.append(
                    f"| `{acc.alias}` | `{acc.role}` | `{acc.surface or '-'}` | `{_fmt_cell(json.dumps(acc.attributes or {}, ensure_ascii=False), 160)}` |"
                )
        if account_ownership_rows:
            adm_lines.append("\n## 各账号名下数据量统计\n")
            adm_lines.append("| 账号 | 角色 | 表名 | 归属列 | 匹配值 | 行数 | 样例主键 ID |")
            adm_lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for r in account_ownership_rows:
                adm_lines.append(
                    f"| `{r['account']}` | `{r['role']}` | `{r['table']}` | `{r['column']}` | "
                    f"`{r['match_value']}` | {r['row_count']} | `{r['sample_ids']}` |"
                )
        else:
            adm_lines.append("\n> 未在当前库表中匹配到与测试账号公开属性同名的归属列。\n")

        if cross_target_rows:
            adm_lines.append("\n## 跨部门 / 跨账号越权测试靶标（IDOR 参考）\n")
            adm_lines.append("| 当前测试账号 | 自身数据范围 | 目标表 | 跨界靶标样本 |")
            adm_lines.append("| --- | --- | --- | --- |")
            for r in cross_target_rows:
                adm_lines.append(
                    f"| `{r['account']}` | `{r['own_scope']}` | `{r['table']}` | {_fmt_cell(r['cross_targets'], 400)} |"
                )
        (cache_dir / "account_data_map.md").write_text("\n".join(adm_lines) + "\n", encoding="utf-8")
        (cache_dir / "account_data_map.json").write_text(
            json.dumps(
                {
                    "database": db_name,
                    "accounts": [a.public_view() for a in cfg.accounts],
                    "ownership": account_ownership_rows,
                    "cross_targets": cross_target_rows,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        # dirty_data_report.md
        dirty_lines = [
            f"# 残留测试数据检测报告：`{db_name}`\n",
            f"- 检测前缀：`{data_prefix}%`",
            f"- 命中残留总行数：**{dirty_total}**\n",
        ]
        if dirty_tables:
            dirty_lines.append("> ⚠️ 检测到历史残留测试数据！编写脚本前请注意避免唯一键冲突，并确保 `cleanup` 彻底清理。\n")
            dirty_lines.append("| 表名 | 命中列 | 残留行数 | 样例记录（脱敏） |")
            dirty_lines.append("| --- | --- | --- | --- |")
            for dt in dirty_tables:
                sample_preview = json.dumps(dt["samples"][:5], ensure_ascii=False)
                dirty_lines.append(
                    f"| `{dt['table']}` | `{dt['column']}` | {dt['dirty_rows']} | `{_fmt_cell(sample_preview, 320)}` |"
                )
        else:
            dirty_lines.append("未检测到带测试前缀的历史残留数据，库表状态洁净。\n")
        (cache_dir / "dirty_data_report.md").write_text("\n".join(dirty_lines) + "\n", encoding="utf-8")

        now_iso = datetime.now(UTC).isoformat()
        meta = {
            "name": db_name,
            "dialect": adapter.dialect,
            "description": desc,
            "collected_at": now_iso,
            "collected_ts": time.time(),
            "ttl_seconds": ttl,
            "tables_count": len(base_tables),
            "views_count": len(views),
            "dictionaries_count": len(dictionary_tables),
            "dirty_rows_total": dirty_total,
            "tables": [r["name"] for r in relations],
            "foreign_keys_count": len(fk_edges),
            "foreign_keys": fk_edges,
            "dictionary_tables": dictionary_tables,
            "dirty_tables": [{"table": d["table"], "column": d["column"], "dirty_rows": d["dirty_rows"]} for d in dirty_tables],
            "account_matches_count": len(account_ownership_rows),
            "error": "",
        }
        (cache_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        readme_lines = [
            f"# 只读业务数据库深层画像：`{db_name}`\n",
            f"- 说明：{desc or '（无描述）'}",
            f"- 方言：`{adapter.dialect}`",
            f"- 采集时间：`{now_iso}`（缓存 TTL：{ttl}s）",
            f"- 表数量：**{len(base_tables)}** | 视图数量：**{len(views)}** | 字典快照：**{len(dictionary_tables)}**",
            f"- `[AQA-TEST]` 残留测试数据：**{dirty_total}** 行\n",
            "## 文件导航",
            "- `SUMMARY.md`：全库表/视图清单与外键关系拓扑",
            f"- `tables/<table_name>.md`：单表 DDL、字段注释、最多 {SAMPLE_ROWS_LIMIT} 行脱敏样例与状态/枚举列 DISTINCT 分布",
            f"- `dictionaries/<table_name>.md`：字典/角色/权限/配置小表（≤{DICT_MAX_ROWS} 行）全量脱敏快照",
            "- `account_data_map.md`：测试账号数据归属统计与跨部门/跨角色越权靶标",
            "- `dirty_data_report.md`：历史残留测试数据告警\n",
        ]
        (cache_dir / "README.md").write_text("\n".join(readme_lines), encoding="utf-8")

        _sync_dir(cache_dir, target_out)
        return {**meta, "cache_hit": False, "out_dir": str(target_out)}
    except Exception as exc:  # noqa: BLE001
        err_meta = _write_error_artifacts(cache_dir, db_name, desc, f"{type(exc).__name__}: {exc}")
        _sync_dir(cache_dir, target_out)
        return {**err_meta, "cache_hit": False, "out_dir": str(target_out)}
    finally:
        adapter.close()


def collect_project_db_schemas(
    cfg: ProjectConfig,
    dsn_overrides: dict[str, str],
    out_dir: Path,
    project_id: str,
    force_refresh: bool = False,
    db_filter: list[str] | None = None,
) -> list[dict[str, Any]]:
    """批量采集项目已配置的只读数据库深层画像。"""
    out_base = Path(out_dir)
    out_base.mkdir(parents=True, exist_ok=True)
    wanted = set(db_filter) if db_filter else None
    results: list[dict[str, Any]] = []
    for db_name in cfg.databases:
        if wanted is not None and db_name not in wanted:
            continue
        res = collect_database_schema(
            cfg=cfg,
            db_name=db_name,
            dsn_overrides=dsn_overrides,
            out_dir=out_base / _safe_name(db_name),
            project_id=project_id,
            force_refresh=force_refresh,
        )
        results.append(res)
    return results


def get_db_cache_status(project_id: str, db_names: list[str]) -> list[dict[str, Any]]:
    """只读读取项目各数据库缓存状态（不触发数据库直连）。"""
    ttl = _cache_ttl_s()
    now = time.time()
    out: list[dict[str, Any]] = []
    for name in db_names:
        meta_path = _db_cache_dir(project_id, name) / "meta.json"
        if not meta_path.exists():
            out.append(
                {
                    "name": name,
                    "cached": False,
                    "stale": True,
                    "dialect": "",
                    "collected_at": "",
                    "age_seconds": None,
                    "ttl_seconds": ttl,
                    "tables_count": 0,
                    "views_count": 0,
                    "dictionaries_count": 0,
                    "dirty_rows_total": 0,
                    "tables": [],
                    "foreign_keys_count": 0,
                    "foreign_keys": [],
                    "error": "",
                }
            )
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            cts = float(meta.get("collected_ts") or 0)
            age = max(0, int(now - cts)) if cts > 0 else None
            stale = (age is None) or (age >= ttl) or bool(meta.get("error"))
            out.append(
                {
                    "name": name,
                    "cached": not bool(meta.get("error")),
                    "stale": stale,
                    "dialect": str(meta.get("dialect") or ""),
                    "collected_at": str(meta.get("collected_at") or ""),
                    "age_seconds": age,
                    "ttl_seconds": int(meta.get("ttl_seconds") or ttl),
                    "tables_count": int(meta.get("tables_count") or 0),
                    "views_count": int(meta.get("views_count") or 0),
                    "dictionaries_count": int(meta.get("dictionaries_count") or 0),
                    "dirty_rows_total": int(meta.get("dirty_rows_total") or 0),
                    "tables": list(meta.get("tables") or []),
                    "foreign_keys_count": int(meta.get("foreign_keys_count") or len(meta.get("foreign_keys") or [])),
                    "foreign_keys": list(meta.get("foreign_keys") or []),
                    "dirty_tables": list(meta.get("dirty_tables") or []),
                    "account_matches_count": int(meta.get("account_matches_count") or 0),
                    "error": str(meta.get("error") or ""),
                }
            )
        except Exception as exc:  # noqa: BLE001
            out.append(
                {
                    "name": name,
                    "cached": False,
                    "stale": True,
                    "dialect": "",
                    "collected_at": "",
                    "age_seconds": None,
                    "ttl_seconds": ttl,
                    "tables_count": 0,
                    "views_count": 0,
                    "dictionaries_count": 0,
                    "dirty_rows_total": 0,
                    "tables": [],
                    "foreign_keys_count": 0,
                    "foreign_keys": [],
                    "error": f"读取缓存元数据失败: {exc}",
                }
            )
    return out
