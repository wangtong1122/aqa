"""AQA v2 平台数据库 ORM 表模型（以 `项目 -> 版本 -> 需求` 为三级主轴）。

MySQL 8.0 专项适配说明：
- 时间列统一使用 `UTCDateTime`：在 MySQL 下编译为 `DATETIME(6)`（保留微秒精度，确保同秒插入记录的排序稳定），
  写入前统一归一化为 UTC 无时区时间，读出后还原为带 `UTC` 时区的 `datetime`；
- 长文本列显式区分 `MEDIUM_TEXT`（16 MB）与 `LONG_TEXT`（4 GB），规避 MySQL 默认 `TEXT` 仅 64 KB
  在严格模式下触发 `DataError 1406` 的截断风险；
- 所有表统一使用 `InnoDB` 引擎与 `utf8mb4_unicode_ci` 字符集（定义于 `Base.__table_args__` 与 `MYSQL_TABLE_ARGS`）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    LargeBinary,
    Text,
    TypeDecorator,
)
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.dialects.mysql import LONGTEXT, MEDIUMBLOB, MEDIUMTEXT

from aqa.db.session import Base

MYSQL_TABLE_ARGS = Base.__table_args__

# 跨方言长文本列类型：MySQL 使用 MEDIUMTEXT / LONGTEXT，SQLite 测试仍为 TEXT
MATERIAL_BLOB = LargeBinary().with_variant(MEDIUMBLOB(), "mysql")
MEDIUM_TEXT = Text().with_variant(MEDIUMTEXT(), "mysql")
LONG_TEXT = Text().with_variant(LONGTEXT(), "mysql")


class UTCDateTime(TypeDecorator[datetime]):
    """UTC 时区安全的时间列类型（MySQL 编译为 `DATETIME(6)`）。"""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "mysql":
            return dialect.type_descriptor(MYSQL_DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        # MySQL 与 SQLite 不保存时区偏移，先转换为 UTC 墙钟时间再剥离 tzinfo
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def _table_args(*constraints: Any, comment: str = "") -> tuple[Any, ...] | dict[str, str]:
    """合并表级约束、MySQL InnoDB/utf8mb4 选项与中文表注释。"""
    opts = dict(MYSQL_TABLE_ARGS)
    if comment:
        opts["comment"] = comment
    if not constraints:
        return opts
    return (*constraints, opts)


def _uuid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(UTC)
