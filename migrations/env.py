"""Alembic 迁移运行环境配置。

- 自动加载 `.env`（若存在）并通过 `aqa.db.session.database_url()` 读取归一化后的 MySQL 8.0 连接串；
- 支持离线模式（`alembic upgrade head --sql` 生成纯 SQL 脚本）与在线模式；
- 支持由 `init_db()` 通过 `config.attributes["connection"]` 复用已持有 MySQL 咨询锁的连接；
- SQLite（仅用于单元测试）自动开启 `render_as_batch=True` 以便支持列变更迁移。
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

import aqa.db.tables  # noqa: F401 - 确保全部 26 张 ORM 表注册至 Base.metadata
from aqa.config import aqa_home
from aqa.db.session import Base, database_url
from aqa.db.tables import UTCDateTime

load_dotenv(aqa_home() / ".env", override=False)

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolved_url() -> str:
    """获取当前迁移连接串，优先使用调用方通过 `config` 注入的值。"""
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured:
        return configured
    return database_url()


def run_migrations_offline() -> None:
    """离线模式：仅输出目标方言的 DDL SQL，不实际建立数据库连接。"""
    url = _resolved_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def _render_item(type_: str, obj: object, _autogen_context: object):  # type: ignore[no-untyped-def]
    """将自定义列类型 `UTCDateTime` 在自动生成的迁移脚本中渲染为可读类名。"""
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "UTCDateTime()"
    return False


def _run_with_connection(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        render_item=_render_item,
        render_as_batch=connection.dialect.name == "sqlite",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：在已有连接（含 MySQL 咨询锁）或新建连接上执行迁移。"""
    # 应用启动时复用持锁连接，连接与事务由调用方管理。独立运行 Alembic 时才在这里创建连接。
    external_conn = config.attributes.get("connection")
    if external_conn is not None:
        _run_with_connection(external_conn)
        return

    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _resolved_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        _run_with_connection(connection)
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
