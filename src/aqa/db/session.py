"""数据库连接、会话管理与 Alembic 迁移入口（平台主库统一使用 MySQL 8.0）。

关键工程保障：
1. 从分项配置构造连接串，指向 MySQL 8.0（`mysql+pymysql://...`），自动将 `mysql://` 归一化为 `mysql+pymysql://`
   并补齐 `charset=utf8mb4`；仅在显式传入 `sqlite://` URL 时允许 SQLite（供无库单元测试使用）。
2. 修复 `str(_engine.url)` 掩码密码导致的引擎重复创建/连接池泄漏问题，使用带锁的明文 URL 对比并在切换时 `dispose()`。
3. 为 MySQL 配置 `pool_pre_ping`、`pool_recycle=1800`、`pool_size`/`max_overflow`、超时与 `allow_nan=False`
   的 JSON 序列化器，且在连接建立时统一 `SET SESSION time_zone = '+00:00'`。
4. `init_db()` 统一委托 Alembic 执行版本化迁移（MySQL 下通过 `GET_LOCK` 串行化多 worker 启动竞态）。
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from aqa.config import aqa_home, workspace_root

_DATABASE_FIELDS = ("HOST", "PORT", "NAME", "USERNAME", "PASSWORD")
_MYSQL_MIGRATION_LOCK = "aqa_schema_migration"


class Base(DeclarativeBase):
    """所有平台 ORM 表的 declarative 基类。"""

    # 默认 MySQL 建表选项：InnoDB 引擎 + utf8mb4_unicode_ci（带唯一约束的子表通过 __table_args__ 追加该字典）
    __table_args__: ClassVar[dict[str, str]] = {
        "mysql_engine": "InnoDB",
        "mysql_charset": "utf8mb4",
        "mysql_collate": "utf8mb4_unicode_ci",
    }


_engine_lock = threading.Lock()
_engine: Engine | None = None
_engine_url_raw: str | None = None
_session_factory: sessionmaker[Session] | None = None


def normalize_database_url(raw: str) -> str:
    """校验并归一化平台数据库连接串。

    - `mysql://` 自动补齐 PyMySQL 驱动为 `mysql+pymysql://`，并确保携带 `charset=utf8mb4`；
    - 显式 `sqlite://` / `sqlite+pysqlite://` 仅放行用于单元测试；
    - 其他方言（如 PostgreSQL）直接抛出 `ValueError`，避免误连不支持的数据库。
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("平台数据库连接串不能为空")

    parsed: URL = make_url(cleaned)
    driver = parsed.drivername.lower()

    if driver in ("mysql", "mysql+pymysql"):
        updated = parsed.set(drivername="mysql+pymysql")
        query = dict(updated.query)
        query.setdefault("charset", "utf8mb4")
        updated = updated.set(query=query)
        return updated.render_as_string(hide_password=False)

    if driver.startswith("sqlite"):
        return parsed.render_as_string(hide_password=False)

    raise ValueError(
        f"不支持的平台数据库方言 {parsed.drivername!r}：平台主库统一使用 MySQL 8.0（mysql+pymysql://...）"
    )


def database_environment() -> dict[str, str]:
    """控制面和沙箱使用同一套 AQA 平台库连接配置。"""
    url = os.getenv("AQA_DATABASE_URL", "").strip()
    names = [f"AQA_DATABASE_{field}" for field in _DATABASE_FIELDS]
    # 保留显式 SQLite 测试库和只传 DSN 的调用方。存量 Secret 中的旧 URL 不覆盖新配置。
    if url.startswith("sqlite") or (url and not any(name in os.environ for name in names)):
        return {"AQA_DATABASE_URL": normalize_database_url(url)}
    for name in names:
        if not os.getenv(name, "").strip():
            raise ValueError(f"缺少 {name}")
    port = os.environ["AQA_DATABASE_PORT"]
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("AQA_DATABASE_PORT 端口无效")
    return {name: os.environ[name] for name in names}


def database_url() -> str:
    """使用原始密码构造 MySQL URL，由 SQLAlchemy 负责转义。"""
    env = database_environment()
    if url := env.get("AQA_DATABASE_URL"):
        return url
    return URL.create(
        "mysql+pymysql",
        host=env["AQA_DATABASE_HOST"],
        port=int(env["AQA_DATABASE_PORT"]),
        database=env["AQA_DATABASE_NAME"],
        username=env["AQA_DATABASE_USERNAME"],
        password=env["AQA_DATABASE_PASSWORD"],
        query={"charset": "utf8mb4"},
    ).render_as_string(hide_password=False)


def _json_serializer(obj: Any) -> str:
    """MySQL 8.0 JSON 列拒绝 `NaN`/`Infinity`，因此强制 `allow_nan=False`。"""
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, default=str)


def _build_engine(target: str) -> Engine:
    """按方言构造配置完善的 SQLAlchemy 引擎并注册连接初始化事件。"""
    parsed = make_url(target)
    if parsed.drivername.startswith("sqlite"):
        eng = create_engine(
            target,
            pool_pre_ping=True,
            json_serializer=_json_serializer,
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(eng, "connect")
        def _configure_sqlite(dbapi_conn, _conn_record) -> None:  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA busy_timeout=30000")
            finally:
                cur.close()

        return eng

    # MySQL 8.0 (PyMySQL) 连接池与超时配置，防止 wait_timeout 断链与慢查询挂死
    pool_size = int(os.environ.get("AQA_DB_POOL_SIZE", "10"))
    max_overflow = int(os.environ.get("AQA_DB_MAX_OVERFLOW", "20"))
    pool_recycle = int(os.environ.get("AQA_DB_POOL_RECYCLE", "1800"))
    eng = create_engine(
        target,
        pool_pre_ping=True,
        pool_recycle=pool_recycle,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=30,
        json_serializer=_json_serializer,
        connect_args={
            "charset": "utf8mb4",
            "connect_timeout": 10,
            "read_timeout": 60,
            "write_timeout": 60,
        },
    )

    @event.listens_for(eng, "connect")
    def _configure_mysql(dbapi_conn, _conn_record) -> None:  # type: ignore[no-untyped-def]
        # 统一会话时区为 UTC，与 UTCDateTime 列存取语义保持一致
        cur = dbapi_conn.cursor()
        try:
            cur.execute("SET SESSION time_zone = '+00:00'")
        finally:
            cur.close()

    return eng


def get_engine(url: str | None = None) -> Engine:
    """线程安全地获取全局 SQLAlchemy `Engine`；连接串变更时自动释放旧连接池。"""
    global _engine, _engine_url_raw, _session_factory
    target = normalize_database_url(url) if url is not None else database_url()
    with _engine_lock:
        if _engine is None or _engine_url_raw != target:
            old = _engine
            _engine = _build_engine(target)
            _engine_url_raw = target
            _session_factory = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False, class_=Session)
            if old is not None:
                old.dispose()
        return _engine


def reset_engine() -> None:
    """释放当前全局引擎与会话工厂（主要用于测试隔离）。"""
    global _engine, _engine_url_raw, _session_factory
    with _engine_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _engine_url_raw = None
        _session_factory = None


def _migrations_dir() -> Path:
    """定位 Alembic `migrations` 目录（优先 `AQA_HOME`，回退至源码仓库根目录）。"""
    for candidate in (aqa_home() / "migrations", Path(__file__).resolve().parents[3] / "migrations"):
        if (candidate / "env.py").exists():
            return candidate
    return aqa_home() / "migrations"


def _alembic_config(target_url: str):
    """构造指向 `alembic.ini` 与 `migrations/` 的 Alembic `Config` 对象。"""
    from alembic.config import Config

    script_dir = _migrations_dir()
    ini_path = script_dir.parent / "alembic.ini"
    cfg = Config(str(ini_path)) if ini_path.exists() else Config()
    cfg.set_main_option("script_location", str(script_dir))
    # 避免 configparser 对密码中的 `%` 做插值解析
    cfg.set_main_option("sqlalchemy.url", target_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


def init_db(url: str | None = None, *, run_migrations: bool = True) -> Engine:
    """初始化数据库连接并执行 Alembic Schema 迁移（幂等、并发安全）。

    在 MySQL 下通过 `GET_LOCK` 获取跨进程咨询锁，避免多个并发 worker 同时执行 DDL 触发锁竞争。
    若 `migrations/` 目录缺失（极少数打包隔离场景），回退为 `Base.metadata.create_all`。
    """
    import aqa.db.tables  # noqa: F401 - 确保所有 ORM 表注册到 Base.metadata

    eng = get_engine(url)
    if not run_migrations:
        return eng

    if not (_migrations_dir() / "env.py").exists():
        Base.metadata.create_all(eng)
        return eng

    from alembic import command
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    target_url = eng.url.render_as_string(hide_password=False)
    cfg = _alembic_config(target_url)
    head_rev = ScriptDirectory.from_config(cfg).get_current_head()

    def _apply_if_needed(connection) -> None:  # type: ignore[no-untyped-def]
        # MySQL 下先取得迁移锁再读取当前修订，避免多个进程同时启动时重复执行迁移。
        current_rev = MigrationContext.configure(connection).get_current_revision()
        if current_rev == head_rev and head_rev is not None:
            return
        # 将当前连接交给 Alembic，使版本检查和升级都在同一连接持有的 MySQL 锁内执行。
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")

    with eng.begin() as conn:
        if eng.dialect.name == "mysql":
            acquired = conn.execute(
                text("SELECT GET_LOCK(:name, 30)"), {"name": _MYSQL_MIGRATION_LOCK}
            ).scalar()
            if acquired != 1:
                raise RuntimeError("等待 MySQL 迁移锁超时（30s），请检查是否有其他迁移进程阻塞")
            try:
                _apply_if_needed(conn)
            finally:
                conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": _MYSQL_MIGRATION_LOCK})
        else:
            _apply_if_needed(conn)

    return eng


def _new_session() -> Session:
    if _session_factory is None:
        get_engine()
    assert _session_factory is not None
    db = _session_factory()
    if os.getenv("AQA_SANDBOX") == "1":
        from aqa.db.sandbox_scope import restrict_session

        restrict_session(db, os.getenv("AQA_SANDBOX_PROJECT_ID", ""))
    return db


def get_session() -> Generator[Session, None, None]:
    """FastAPI 请求级数据库会话依赖（正常结束自动关闭，异常由连接池回滚）。

    注意：SSE 流式接口等长生命周期端点**不要**直接依赖 `get_session`，
    应改用短事务 `session_scope()` 及时归还连接，避免耗尽 MySQL 连接池。
    """
    db = _new_session()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """短事务上下文管理器：正常退出自动 `commit`，异常自动 `rollback` 并关闭会话。"""
    db = _new_session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def storage_root() -> Path:
    """返回平台上传附件与探索截图的对象存储根目录（不存在时自动创建）。"""
    root = Path(os.environ.get("AQA_STORAGE_DIR", workspace_root() / "storage")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root
