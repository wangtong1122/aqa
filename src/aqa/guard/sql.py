"""只读 SQL 守卫：只允许单条 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN。

这是应用层的第二道防线；第一道防线是数据库账号本身只授予 SELECT 权限。
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    t
    for t in (
        getattr(exp, name, None)
        for name in (
            "Insert", "Update", "Delete", "Drop", "Create", "Alter", "Merge", "TruncateTable",
            "Grant", "Revoke", "Set", "Into", "Lock", "Copy", "Use", "Commit", "Rollback",
            "Transaction", "LoadData", "Pragma", "Command", "Kill",
        )
    )
    if t is not None
)

DANGEROUS_FUNCS = re.compile(
    r"\b(sleep|benchmark|load_file|pg_sleep|pg_read_file|pg_read_binary_file|pg_ls_dir|dblink\w*|lo_import|"
    r"lo_export|pg_terminate_backend|pg_cancel_backend|get_lock|outfile|dumpfile)\b",
    re.IGNORECASE,
)

ALLOWED_PREFIX = re.compile(r"^\s*(select|with|show|describe|desc|explain|\()", re.IGNORECASE)


class UnsafeSqlError(ValueError):
    pass


def check_readonly_sql(sql: str, dialect: str = "mysql", max_rows: int = 200) -> str:
    """校验并返回可执行的 SQL（必要时追加 LIMIT）。不安全时抛出 UnsafeSqlError。"""
    text = sql.strip().rstrip(";").strip()
    if not text:
        raise UnsafeSqlError("SQL 为空")
    if ";" in text:
        raise UnsafeSqlError("只允许单条语句")
    if not ALLOWED_PREFIX.match(text):
        raise UnsafeSqlError("只允许 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN")
    if DANGEROUS_FUNCS.search(text):
        raise UnsafeSqlError("包含被禁止的函数或子句")
    if re.match(r"^\s*(show|describe|desc)\b", text, re.IGNORECASE):
        return text
    explain = re.match(r"^\s*explain\s+", text, re.IGNORECASE)
    body = text[explain.end() :] if explain else text
    try:
        statements = sqlglot.parse(body, read=dialect)
    except sqlglot.errors.ParseError as exc:
        raise UnsafeSqlError(f"SQL 解析失败: {exc}") from exc
    if len(statements) != 1 or statements[0] is None:
        raise UnsafeSqlError("只允许单条语句")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)):
        raise UnsafeSqlError(f"不允许的语句类型: {type(tree).__name__}")
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise UnsafeSqlError(f"包含不允许的操作: {type(node).__name__}")
    if explain:
        return text
    if isinstance(tree, exp.Select) and tree.args.get("limit") is None:
        return f"{body} LIMIT {int(max_rows)}"
    if not isinstance(tree, exp.Select):
        return f"SELECT * FROM ({body}) AS aqa_sub LIMIT {int(max_rows)}"
    return body
