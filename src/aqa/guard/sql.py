"""只读 SQL 守卫：仅允许单条 `SELECT` / `WITH` / `SHOW` / `DESCRIBE` / `EXPLAIN`。

这是应用层的第一道语法级防线（基于 `sqlglot` AST 解析）；底层仍叠加数据库会话只读事务
与最小权限只读账号作为纵深防御。
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

# 禁止出现在语法树任意位置的写/改/锁/事务/管理类 AST 节点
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

# 禁止调用的耗时阻塞、文件读写或锁竞争函数
DANGEROUS_FUNCS = re.compile(
    r"\b(sleep|benchmark|load_file|get_lock|release_lock|outfile|dumpfile|"
    r"pg_sleep|pg_read_file|pg_read_binary_file|pg_ls_dir|dblink\w*|lo_import|"
    r"lo_export|pg_terminate_backend|pg_cancel_backend)\b",
    re.IGNORECASE,
)

ALLOWED_PREFIX = re.compile(r"^\s*(select|with|show|describe|desc|explain|\()", re.IGNORECASE)
# 仅用于 sqlglot 语法解析阶段替换 PyMySQL 参数占位符（`%s` / `%(name)s`），不改动实际执行文本
_PYFORMAT_PLACEHOLDER_RE = re.compile(r"%(?:\([A-Za-z_][A-Za-z0-9_]*\))?s")
_STRING_LITERAL_RE = re.compile(r"'(?:''|\\.|[^'\\])*'|\"(?:\"\"|\\.|[^\"\\])*\"")


class UnsafeSqlError(ValueError):
    """当 SQL 违反只读守卫规则时抛出。"""


def _replace_pyformat_outside_quotes(sql: str) -> str:
    """将字符串字面量之外的 PyMySQL `%s`/`%(k)s` 占位符替换为 `?`，供 `sqlglot` 解析。"""
    def _sub_segment(seg: str) -> str:
        return _PYFORMAT_PLACEHOLDER_RE.sub("?", seg)

    out: list[str] = []
    pos = 0
    for m in _STRING_LITERAL_RE.finditer(sql):
        out.append(_sub_segment(sql[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_sub_segment(sql[pos:]))
    return "".join(out)


def _has_semicolon_outside_quotes(sql: str) -> bool:
    """检查字符串字面量之外是否存在分号（拦截多语句注入，允许值内包含分号）。"""
    stripped = _STRING_LITERAL_RE.sub("''", sql)
    return ";" in stripped


def check_readonly_sql(sql: str, dialect: str = "mysql", max_rows: int = 200) -> str:
    """校验并返回可执行的只读 SQL（必要时补齐 `LIMIT`）。不安全时抛出 `UnsafeSqlError`。"""
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise UnsafeSqlError("SQL 为空")
    if _has_semicolon_outside_quotes(text):
        raise UnsafeSqlError("只允许单条语句")
    if not ALLOWED_PREFIX.match(text):
        raise UnsafeSqlError("只允许 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN")
    if DANGEROUS_FUNCS.search(_STRING_LITERAL_RE.sub("''", text)):
        raise UnsafeSqlError("包含被禁止的函数或子句")
    if re.match(r"^\s*(show|describe|desc)\b", text, re.IGNORECASE):
        return text

    explain = re.match(r"^\s*explain\s+", text, re.IGNORECASE)
    body = text[explain.end() :] if explain else text

    parse_input = _replace_pyformat_outside_quotes(body) if dialect == "mysql" else body
    has_pyformat = parse_input != body
    try:
        statements = sqlglot.parse(parse_input, read=dialect)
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

    # 含 PyMySQL 占位符时保留原始 `%s` 文本，仅在缺失 LIMIT 时追加；其余走 sqlglot AST 重写
    if isinstance(tree, exp.Select):
        if tree.args.get("limit") is None:
            return f"{body} LIMIT {int(max_rows)}" if has_pyformat else tree.limit(int(max_rows)).sql(dialect=dialect)
        return body
    return f"SELECT * FROM ({body}) AS aqa_sub LIMIT {int(max_rows)}"
