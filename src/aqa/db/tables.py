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
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.dialects.mysql import LONGTEXT, MEDIUMBLOB, MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.session import Base

# MySQL 统一建表属性（含唯一约束的表通过 `_table_args` 附加到末尾）
MYSQL_TABLE_ARGS: dict[str, str] = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_unicode_ci",
}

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


class ModelConfigRow(Base):
    """整份配置原子更新。使用文本保留模型顺序，避免 MySQL JSON 重排影响首个模型兜底。"""

    __tablename__ = "model_configs"
    __table_args__ = _table_args(comment="平台模型配置")

    scope: Mapped[str] = mapped_column(String(32), primary_key=True, comment="平台配置固定为 global")
    config_json: Mapped[str] = mapped_column(
        MEDIUM_TEXT, comment="代理、供应商、模型与路由的有序 JSON，内联密钥加密保存"
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, onupdate=_now)


# ---------------------------------------------------------------- 用户与项目隔离


class UserRow(Base):
    """平台登录用户表。"""

    __tablename__ = "users"
    __table_args__ = _table_args(comment="平台用户账号")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, comment="登录用户名")
    display_name: Mapped[str] = mapped_column(String(128), comment="显示名称")
    role: Mapped[str] = mapped_column(String(24), default="qa", comment="角色：admin|qa|viewer")
    password_hash: Mapped[str] = mapped_column(String(256), comment="密码哈希（Argon2id）")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class ProjectRow(Base):
    """被测项目主表。"""

    __tablename__ = "projects"
    __table_args__ = _table_args(comment="被测项目主表")

    id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="项目唯一 slug")
    code: Mapped[str] = mapped_column(String(24), unique=True, comment="用例编号前缀")
    name: Mapped[str] = mapped_column(String(128), comment="项目名称")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="项目说明")
    data_prefix: Mapped[str] = mapped_column(String(64), default="[AQA-TEST]", comment="测试数据命名前缀")
    default_auth: Mapped[dict] = mapped_column(JSON, default=dict, comment="默认认证策略配置")
    default_headers: Mapped[dict] = mapped_column(JSON, default=dict, comment="默认请求头")
    allowed_hosts: Mapped[list] = mapped_column(JSON, default=list, comment="出口域名白名单")
    timeout_s: Mapped[float] = mapped_column(Float, default=20.0, comment="默认请求超时秒数")
    auto_confirm_repro_defect: Mapped[bool] = mapped_column(Boolean, default=False, comment="复现成功是否自动确认缺陷")
    agent_skills: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="项目专属技能及生效环节")
    record_video_on_failure: Mapped[bool] = mapped_column(Boolean, default=True, comment="失败或异常时是否保留 Playwright 录屏")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class ProjectMemberRow(Base):
    """项目成员与访问权限关联表。"""

    __tablename__ = "project_members"
    __table_args__ = _table_args(UniqueConstraint("project_id", "user_id", name="uq_project_member"), comment="项目成员授权")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(24), default="qa", comment="项目内角色：owner|qa|viewer")


class AppSurfaceRow(Base):
    """项目下的“端”配置：支持多端多代码仓库（如企管端、员工端、H5、网关 API）。"""

    __tablename__ = "app_surfaces"
    __table_args__ = _table_args(UniqueConstraint("project_id", "code", name="uq_project_surface_code"), comment="项目系统入口（端）")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48), comment="端标识：web|h5|api|admin_web|emp_h5")
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(24), default="web", comment="端形态：web|h5|api|miniapp")
    base_url: Mapped[str] = mapped_column(String(512), default="")
    repo_name: Mapped[str] = mapped_column(String(128), default="")
    repo_path: Mapped[str] = mapped_column(String(512), default="")
    repo_git_url: Mapped[str] = mapped_column(String(512), default="")
    repo_branch: Mapped[str] = mapped_column(String(128), default="main")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs")
    default_auth: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ProjectAccountRow(Base):
    """项目测试账号，敏感凭证经 AES-GCM 加密保存（Agent 永不可见明文）。"""

    __tablename__ = "project_accounts"
    __table_args__ = _table_args(UniqueConstraint("project_id", "alias", name="uq_project_account_alias"), comment="项目托管测试账号")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    alias: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(64), default="USER")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    auth_override: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)
    credentials_encrypted: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class ProjectRepoRow(Base):
    """项目关联的独立代码仓库（支持微服务多仓、前后端多仓、文档库）。"""

    __tablename__ = "project_repos"
    __table_args__ = _table_args(comment="项目关联代码仓库")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    repo_type: Mapped[str] = mapped_column(String(24), default="backend", comment="backend|frontend|fullstack|docs|other")
    local_path: Mapped[str] = mapped_column(String(512), default="")
    git_url: Mapped[str] = mapped_column(String(512), default="")
    branch: Mapped[str] = mapped_column(String(128), default="main")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class ProjectDatabaseRow(Base):
    """被测项目只读 MySQL 数据库连接配置（密码加密存库）。"""

    __tablename__ = "project_databases"
    __table_args__ = _table_args(UniqueConstraint("project_id", "name", name="uq_project_db_name"), comment="项目只读业务数据库")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    db_type: Mapped[str] = mapped_column(String(24), default="mysql", comment="数据库类型（固定 mysql）")
    host: Mapped[str] = mapped_column(String(256), default="")
    port: Mapped[int] = mapped_column(Integer, default=3306)
    database: Mapped[str] = mapped_column(String(128), default="", comment="数据库名（SQLAlchemy 自动反引号转义）")
    username: Mapped[str] = mapped_column(String(128), default="")
    password_encrypted: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    dsn_encrypted: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="兼容加密完整 DSN（及单测 SQLite 注入）")
    dsn_env: Mapped[str] = mapped_column(String(128), default="")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    max_rows: Mapped[int] = mapped_column(Integer, default=200)


class SurfaceContractRow(Base):
    """端间契约表：显式描述跨端交互关系（如 企管端 -> 员工端 共享的接口与数据表）。"""

    __tablename__ = "surface_contracts"
    __table_args__ = _table_args(comment="跨端交互契约")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    source_surface: Mapped[str] = mapped_column(String(48))
    target_surface: Mapped[str] = mapped_column(String(48))
    shared_apis: Mapped[list] = mapped_column(JSON, default=list)
    shared_tables: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


# ---------------------------------------------------------------- 业务规则与知识库


class BusinessRuleRow(Base):
    """项目业务规则表（变更时联动标记关联测试用例待复审）。"""

    __tablename__ = "business_rules"
    __table_args__ = _table_args(UniqueConstraint("project_id", "code", name="uq_project_rule_code"), comment="项目业务规则")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48), comment="规则编号，如 BR-0001")
    title: Mapped[str] = mapped_column(String(200))
    module: Mapped[str] = mapped_column(String(128), default="")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    category: Mapped[str] = mapped_column(String(48), default="business")
    content: Mapped[str] = mapped_column(MEDIUM_TEXT)
    trace: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="active", comment="active|disabled")
    source: Mapped[str] = mapped_column(String(24), default="manual", comment="manual|import|code_scan")
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class KnowledgeDocRow(Base):
    """项目知识库文档表（使用 LONGTEXT 承载大型历史文档与导出用例）。"""

    __tablename__ = "knowledge_docs"
    __table_args__ = _table_args(comment="项目知识库文档")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(48), default="domain")
    content_md: Mapped[str] = mapped_column(LONG_TEXT, default="")
    source_file: Mapped[str] = mapped_column(String(512), default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


# ---------------------------------------------------------------- 版本与需求


class VersionRow(Base):
    """项目发布版本/迭代目录表。"""

    __tablename__ = "versions"
    __table_args__ = _table_args(UniqueConstraint("project_id", "name", name="uq_project_version_name"), comment="项目版本目录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    status: Mapped[str] = mapped_column(String(24), default="active", comment="active|released|archived")
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否为项目只读基线聚合版本")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class SourceSnapshotRow(Base):
    """版本源码快照。文件清单与源码放共享盘，数据库只保存索引和比较结果。"""

    __tablename__ = "source_snapshots"
    __table_args__ = _table_args(
        UniqueConstraint("version_id", "name", name="uq_source_version_name"),
        comment="子版本源码包",
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255))
    file_count: Mapped[int] = mapped_column(Integer)
    comparison: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class RequirementRow(Base):
    """版本下的需求记录表。"""

    __tablename__ = "requirements"
    __table_args__ = _table_args(comment="版本需求文档")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48), default="")
    title: Mapped[str] = mapped_column(String(256))
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    acceptance_criteria_md: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    repo_doc_paths: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="active", comment="draft|active|archived")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class RequirementFileRow(Base):
    """需求附件与多格式解析产物表（使用 LONGTEXT 承载完整 Markdown）。"""

    __tablename__ = "requirement_files"
    __table_args__ = _table_args(comment="需求上传附件")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    requirement_id: Mapped[str] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(256))
    file_role: Mapped[str] = mapped_column(String(32), default="prd", comment="prd|prototype|design|other")
    ext: Mapped[str] = mapped_column(String(16))
    content_type: Mapped[str] = mapped_column(String(128), default="")
    storage_path: Mapped[str] = mapped_column(String(512))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    parsed_md: Mapped[str] = mapped_column(LONG_TEXT, default="")
    parse_status: Mapped[str] = mapped_column(String(24), default="parsed", comment="parsed|partial|failed")
    parse_error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


# ---------------------------------------------------------------- 用例、评审与脚本


class ReviewChecklistRow(Base):
    """自定义用例评审规则与检查清单（写入 AI 用例评审 Prompt）。"""

    __tablename__ = "review_checklists"
    __table_args__ = _table_args(comment="用例评审检查清单")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    prompt_instructions: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class TestCaseRow(Base):
    """测试用例主表（审核生效后通过 `locked_hash` 锁定预期）。"""

    __tablename__ = "test_cases"
    __table_args__ = _table_args(comment="测试用例")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String(48), index=True, comment="用例编号，如 TP-PROJ-0001")
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(300))
    module: Mapped[str] = mapped_column(String(128), default="")
    dimension: Mapped[str] = mapped_column(String(32), default="functional")
    priority: Mapped[str] = mapped_column(String(8), default="P1")
    kinds: Mapped[list] = mapped_column(JSON, default=list)
    surfaces: Mapped[list] = mapped_column(JSON, default=list)
    actor: Mapped[str] = mapped_column(String(64), default="")
    actors: Mapped[list] = mapped_column(JSON, default=list)
    preconditions: Mapped[list] = mapped_column(JSON, default=list)
    setup_steps: Mapped[list] = mapped_column(JSON, default=list)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    teardown_steps: Mapped[list] = mapped_column(JSON, default=list)
    expectations: Mapped[list] = mapped_column(JSON, default=list)
    rule_ids: Mapped[list] = mapped_column(JSON, default=list)
    trace: Mapped[dict] = mapped_column(JSON, default=dict)
    rationale: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    status: Mapped[str] = mapped_column(String(24), default="in_review")
    in_regression: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    baseline_regression: Mapped[bool] = mapped_column(Boolean, default=False, index=True, comment="是否纳入项目基线核心回归池")
    regression_kind: Mapped[str] = mapped_column(String(16), default="api")
    version: Mapped[int] = mapped_column(Integer, default=1)
    locked_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    review_feedback: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class TestReviewRow(Base):
    """AI 用例评审报告记录表（`requirement_id` 可空以支持无需求自主评审）。"""

    __tablename__ = "test_reviews"
    __table_args__ = _table_args(comment="用例评审记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, index=True)
    checklist_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("review_checklists.id", ondelete="SET NULL"), nullable=True)
    model: Mapped[str] = mapped_column(String(64), default="")
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)
    missing_scenarios: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="completed")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class TestScriptRow(Base):
    """自动化测试脚本版本表（`source_code` 使用 LONGTEXT）。"""

    __tablename__ = "test_scripts"
    __table_args__ = _table_args(comment="自动化测试脚本")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    test_case_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True)
    test_case_version: Mapped[int] = mapped_column(Integer, default=1)
    expected_hash: Mapped[str] = mapped_column(String(128), default="", comment="生成/保存时的用例预期哈希")
    script_hash: Mapped[str] = mapped_column(String(128), default="", comment="脚本源码 SHA-256")
    kind: Mapped[str] = mapped_column(String(24), default="executable", comment="executable|regression_api")
    version: Mapped[int] = mapped_column(Integer, default=1)
    filename: Mapped[str] = mapped_column(String(200))
    source_code: Mapped[str] = mapped_column(LONG_TEXT)
    assertions: Mapped[list] = mapped_column(JSON, default=list)
    verification_status: Mapped[str] = mapped_column(String(24), default="passed", comment="passed|product_defect|unverified")
    verification_note: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    change_reason: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


# ---------------------------------------------------------------- 执行、缺陷与进化


class RunManifestRow(Base):
    """不可变执行范围与必测清单头表（`id` 即冻结的 `scope_id`）。"""

    __tablename__ = "run_manifests"
    __table_args__ = _table_args(comment="不可变必测清单")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    scope_type: Mapped[str] = mapped_column(
        String(24), default="version", comment="version|requirement|regression|baseline_regression|custom"
    )
    scope_level: Mapped[str] = mapped_column(String(16), default="full", comment="full|partial")
    build_id: Mapped[str] = mapped_column(String(128), default="")
    environment: Mapped[str] = mapped_column(String(64), default="default")
    requirement_ids: Mapped[list] = mapped_column(JSON, default=list)
    include_regression: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="frozen", comment="frozen|running|completed|blocked|failed")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class RunManifestItemRow(Base):
    """必测清单条目快照表（按用例与参数组合键唯一）。"""

    __tablename__ = "run_manifest_items"
    __table_args__ = _table_args(
        UniqueConstraint("manifest_id", "test_case_id", "param_key", name="uq_manifest_case_param"),
        comment="必测清单条目",
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    manifest_id: Mapped[str] = mapped_column(String(36), ForeignKey("run_manifests.id", ondelete="CASCADE"), index=True)
    test_case_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True
    )
    requirement_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    test_case_code: Mapped[str] = mapped_column(String(48), default="")
    priority: Mapped[str] = mapped_column(String(8), default="P1")
    case_status: Mapped[str] = mapped_column(String(24), default="in_review")
    test_case_version: Mapped[int] = mapped_column(Integer, default=1)
    expected_hash: Mapped[str] = mapped_column(String(128), default="")
    script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    script_hash: Mapped[str] = mapped_column(String(128), default="")
    script_status: Mapped[str] = mapped_column(
        String(24), default="missing", comment="ready|product_defect|unverified|missing|stale"
    )
    param_key: Mapped[str] = mapped_column(String(128), default="default")
    origin: Mapped[str] = mapped_column(String(24), default="scope", comment="scope|regression|supplemented")
    is_mandatory: Mapped[bool] = mapped_column(Boolean, default=False)
    execution_status: Mapped[str] = mapped_column(
        String(24),
        default="planned",
        comment="planned|ready|passed|failed|error|skipped|blocked|stale|unverified",
    )
    reason_code: Mapped[str] = mapped_column(String(64), default="")
    reason_detail: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class TestRunRow(Base):
    """测试执行批次表。"""

    __tablename__ = "test_runs"
    __table_args__ = _table_args(comment="测试执行批次")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    manifest_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="SET NULL"), nullable=True, index=True
    )
    build_id: Mapped[str] = mapped_column(String(128), default="")
    environment: Mapped[str] = mapped_column(String(64), default="default")
    kind: Mapped[str] = mapped_column(String(24), default="requirement", comment="requirement|regression|repro|trial")
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="running", comment="queued|running|completed|failed")
    model: Mapped[str] = mapped_column(String(64), default="")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    artifacts_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict, comment="录屏与 Trace 产物元数据")
    triggered_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class TestResultRow(Base):
    """单条用例执行明细与失败分诊记录表。"""

    __tablename__ = "test_results"
    __table_args__ = _table_args(comment="测试用例执行结果")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), index=True)
    manifest_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifest_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    test_case_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, index=True)
    test_case_code: Mapped[str] = mapped_column(String(48), default="")
    test_case_version: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="执行时的用例版本号")
    locked_hash: Mapped[str] = mapped_column(String(128), default="", comment="执行时的预期哈希")
    script_version: Mapped[int] = mapped_column(Integer, default=1)
    script_hash: Mapped[str] = mapped_column(String(128), default="", comment="执行时的脚本 SHA-256")
    param_key: Mapped[str] = mapped_column(String(128), default="default", comment="参数组合唯一键")
    is_valid_for_gate: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否可计入发布门禁（需命中必测断言且非试跑）")
    outcome: Mapped[str] = mapped_column(String(16), comment="passed|failed|error|skipped")
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)
    expectation_results: Mapped[list] = mapped_column(JSON, default=list)
    cleanup_results: Mapped[list] = mapped_column(JSON, default=list)
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    error_message: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    diagnosis_category: Mapped[str] = mapped_column(String(32), default="")
    diagnosis_reasoning: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    healed_script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class DefectRow(Base):
    """缺陷中心记录表。"""

    __tablename__ = "defects"
    __table_args__ = _table_args(comment="缺陷记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String(48), index=True, comment="缺陷编号，如 DEF-0001")
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    test_case_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True)
    source_run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(300))
    severity: Mapped[str] = mapped_column(String(24), default="major", comment="critical|major|minor|trivial")
    defect_type: Mapped[str] = mapped_column(String(64), default="其他")
    status: Mapped[str] = mapped_column(String(24), default="pending_confirm", comment="pending_confirm|open|closed|rejected_fp")
    steps: Mapped[list] = mapped_column(JSON, default=list)
    expected: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    actual: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    root_cause: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    repro_count: Mapped[int] = mapped_column(Integer, default=0)
    repro_total: Mapped[int] = mapped_column(Integer, default=0)
    fingerprint: Mapped[str] = mapped_column(String(128), default="", index=True, comment="归一化故障指纹")
    build_id: Mapped[str] = mapped_column(String(128), default="", comment="发现缺陷的构建标识")
    fix_build_id: Mapped[str] = mapped_column(String(128), default="", comment="待复测或已修复的构建标识")
    verified_build_id: Mapped[str] = mapped_column(String(128), default="", comment="最近一次复测通过的构建标识")
    verification_status: Mapped[str] = mapped_column(
        String(24),
        default="",
        comment="复测状态：''|pending_retest|verified|reopened|blocked|exception_closed",
    )
    close_reason: Mapped[str | None] = mapped_column(MEDIUM_TEXT, nullable=True, default="", comment="未复测手动例外关闭原因")
    reopen_count: Mapped[int] = mapped_column(Integer, default=0, comment="修复复测失败重开次数")
    related_defect_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list, comment="弱匹配可能相关缺陷 ID 列表")
    source_kind: Mapped[str] = mapped_column(String(24), default="executable")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_note: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class DefectObservationRow(Base):
    """缺陷独立观察与复现尝试记录表（按唯一 `attempt_id` 幂等聚合）。"""

    __tablename__ = "defect_observations"
    __table_args__ = _table_args(comment="缺陷观察与复现记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    defect_id: Mapped[str] = mapped_column(String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True)
    attempt_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, comment="唯一尝试标识")
    test_case_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    build_id: Mapped[str] = mapped_column(String(128), default="")
    surface: Mapped[str] = mapped_column(String(48), default="")
    source_kind: Mapped[str] = mapped_column(String(24), default="executable")
    outcome: Mapped[str] = mapped_column(
        String(24), default="failed", comment="failed|passed|error|timeout|skipped|different_assertion"
    )
    assertion_id: Mapped[str] = mapped_column(String(64), default="")
    diff_type: Mapped[str] = mapped_column(String(64), default="")
    fingerprint: Mapped[str] = mapped_column(String(128), default="", index=True)
    is_independent_repro: Mapped[bool] = mapped_column(Boolean, default=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    matched_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    title: Mapped[str] = mapped_column(String(300), default="")
    defect_type: Mapped[str] = mapped_column(String(64), default="")
    steps: Mapped[list] = mapped_column(JSON, default=list)
    expected: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    actual: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    root_cause: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    merged_from_defect_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class DefectCaseLinkRow(Base):
    """缺陷与测试用例多对多关联表。"""

    __tablename__ = "defect_case_links"
    __table_args__ = _table_args(
        UniqueConstraint("defect_id", "test_case_id", name="uq_defect_case_link"),
        comment="缺陷与用例关联",
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    defect_id: Mapped[str] = mapped_column(String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True)
    test_case_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True)
    relation: Mapped[str] = mapped_column(String(24), default="primary", comment="primary|linked|split")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class DefectVerificationRow(Base):
    """缺陷修复验证（复测）执行记录表。"""

    __tablename__ = "defect_verifications"
    __table_args__ = _table_args(comment="缺陷修复验证记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    defect_id: Mapped[str] = mapped_column(String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    version_id: Mapped[str] = mapped_column(String(36), index=True)
    run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    manifest_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="SET NULL"), nullable=True
    )
    fix_build_id: Mapped[str] = mapped_column(String(128), default="")
    baseline_build_id: Mapped[str] = mapped_column(String(128), default="")
    environment: Mapped[str] = mapped_column(String(64), default="default")
    status: Mapped[str] = mapped_column(String(24), default="running", comment="running|passed|failed|blocked")
    original_assertion_id: Mapped[str] = mapped_column(String(64), default="")
    retest_case_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    regression_case_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    triggered_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class DefectPatternRow(Base):
    """质量进化中心：缺陷模式库（历史错题本，反哺用例生成与评审清单）。"""

    __tablename__ = "defect_patterns"
    __table_args__ = _table_args(comment="缺陷避坑模式库")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    defect_type: Mapped[str] = mapped_column(String(64), default="其他")
    severity: Mapped[str] = mapped_column(String(24), default="major")
    symptom: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    root_cause_pattern: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    prevention_rule: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    linked_defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class ReleaseDecisionRow(Base):
    """质量进化中心：版本发布门禁检查清单与历史决策。"""

    __tablename__ = "release_decisions"
    __table_args__ = _table_args(comment="版本发布门禁决策")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    manifest_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="SET NULL"), nullable=True
    )
    scope_level: Mapped[str] = mapped_column(String(16), default="full", comment="full|partial")
    decision: Mapped[str] = mapped_column(String(16), comment="ALLOW|WARN|BLOCK|UNASSESSED")
    quality_score: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    checklist: Mapped[list] = mapped_column(JSON, default=list)
    blocking_defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


# ---------------------------------------------------------------- 报告与后台任务


class ReportTemplateRow(Base):
    """版本测试报告 Jinja2 Markdown 模板表。"""

    __tablename__ = "report_templates"
    __table_args__ = _table_args(comment="测试报告模板")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    template_md: Mapped[str] = mapped_column(LONG_TEXT)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, onupdate=_now)


class TestReportRow(Base):
    """生成的版本测试报告快照表（Markdown 与 HTML 均使用 LONGTEXT）。"""

    __tablename__ = "test_reports"
    __table_args__ = _table_args(comment="版本测试报告")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    template_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("report_templates.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(256))
    content_md: Mapped[str] = mapped_column(LONG_TEXT)
    content_html: Mapped[str] = mapped_column(LONG_TEXT)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


class AgentTaskRow(Base):
    """后台 AI 工作流任务调度与遥测记录表。"""

    __tablename__ = "agent_tasks"
    __table_args__ = _table_args(comment="后台 AI 任务记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    workflow: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="queued", comment="queued|running|completed|failed|cancelled")
    model: Mapped[str] = mapped_column(String(64), default="")
    execution_mode: Mapped[str] = mapped_column(String(24), default="docker", comment="docker|kubernetes")
    container_ref: Mapped[str] = mapped_column(String(128), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    events: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class ExplorationSessionRow(Base):
    """AI 自主探索测试会话（含步进截图时间线、访问路由、发现缺陷与沉淀用例）。"""

    __tablename__ = "exploration_sessions"
    __table_args__ = _table_args(comment="AI 自主探索会话")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    charter: Mapped[str] = mapped_column(MEDIUM_TEXT)
    persona: Mapped[str] = mapped_column(String(48), default="security_auditor")
    surface_code: Mapped[str] = mapped_column(String(48), default="web")
    actor: Mapped[str] = mapped_column(String(64), default="")
    start_path: Mapped[str] = mapped_column(String(256), default="/")
    max_steps: Mapped[int] = mapped_column(Integer, default=20)
    allow_destructive: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="running", comment="running|completed|failed")
    model: Mapped[str] = mapped_column(String(64), default="")
    task_id: Mapped[str] = mapped_column(String(36), default="")
    steps_executed: Mapped[int] = mapped_column(Integer, default=0)
    pages_visited: Mapped[list] = mapped_column(JSON, default=list)
    step_logs: Mapped[list] = mapped_column(JSON, default=list)
    defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    test_case_ids: Mapped[list] = mapped_column(JSON, default=list)
    artifacts_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict, comment="录屏与 Trace 产物元数据")
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class AuditRow(Base):
    __tablename__ = "audit_events"
    __table_args__ = _table_args(comment="管理操作与业务写入审计，不记录请求正文")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), index=True, default="")
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, index=True)


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = _table_args(comment="按任务追加的执行事件与断线续传游标")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class OutboxRow(Base):
    __tablename__ = "task_outbox"
    __table_args__ = _table_args(comment="MySQL 任务队列，领取时校验状态与轮次")

    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    ready_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, index=True)
    error: Mapped[str] = mapped_column(String(200), default="")


class AttemptRow(Base):
    __tablename__ = "task_attempts"
    __table_args__ = _table_args(comment="任务执行租约和恢复记录")

    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    worker: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    heartbeat: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    note: Mapped[str] = mapped_column(String(255), default="")


class QuotaRow(Base):
    __tablename__ = "resource_quotas"
    __table_args__ = _table_args(comment="全局、项目和模型并发上限")

    scope: Mapped[str] = mapped_column(String(150), primary_key=True)
    capacity: Mapped[int] = mapped_column(Integer)


class ScheduleRow(Base):
    __tablename__ = "task_schedules"
    __table_args__ = _table_args(comment="按上海时区执行的定时测试计划")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    cron: Mapped[str] = mapped_column(String(100))
    created_by: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    last_task: Mapped[str] = mapped_column(String(36), default="")
    note: Mapped[str] = mapped_column(String(120), default="")


class SkillRevisionRow(Base):
    __tablename__ = "skill_revisions"
    __table_args__ = _table_args(comment="项目技能发布前的完整快照，支持按版本回滚")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    skills: Mapped[list] = mapped_column(JSON)
    replaced_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class ApprovalRow(Base):
    __tablename__ = "release_approvals"
    __table_args__ = _table_args(comment="负责人对已冻结的门禁结论签核")

    decision_id: Mapped[str] = mapped_column(ForeignKey("release_decisions.id", ondelete="CASCADE"),primary_key=True)
    approved: Mapped[bool] = mapped_column(Boolean)
    comment: Mapped[str] = mapped_column(String(500))
    reviewer: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class FollowupRow(Base):
    __tablename__ = "defect_followups"
    __table_args__ = _table_args(comment="缺陷指派与跟进记录")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    defect_id: Mapped[str] = mapped_column(ForeignKey("defects.id",ondelete="CASCADE"), index=True)
    assignee: Mapped[str] = mapped_column(String(64))
    author: Mapped[str] = mapped_column(String(64))
    comment: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)


class UsageRow(Base):
    __tablename__ = "ai_usage_records"
    __table_args__ = _table_args(comment="单次智能体用量、成本及输入版本")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    task_id: Mapped[str] = mapped_column(String(160),index=True)
    workflow: Mapped[str] = mapped_column(String(48))
    model: Mapped[str] = mapped_column(String(128))
    tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float,nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    versions: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class NotificationRow(Base):
    __tablename__ = "notifications"
    __table_args__ = _table_args(comment="站内通知及个人已读标记")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    recipient: Mapped[str] = mapped_column(String(64),index=True)
    message: Mapped[str] = mapped_column(String(500))
    seen: Mapped[bool] = mapped_column(Boolean,default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)


class EvaluationRow(Base):
    __tablename__ = "ai_evaluations"
    __table_args__ = _table_args(comment="固定样本评测结果，保留会话所用技能及提示指纹")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    usage_id: Mapped[str] = mapped_column(ForeignKey("ai_usage_records.id",ondelete="CASCADE"),index=True)
    result: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)


class CaseMaterialRow(Base):
    """同名替换只停用旧记录。历史批次仍能按 ID 找到当时的内容。"""

    __tablename__ = "case_materials"
    __table_args__ = _table_args(comment="人工测试物料与数据模板的不可变修订")
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    test_case_id: Mapped[str] = mapped_column(ForeignKey("test_cases.id",ondelete="CASCADE"),index=True)
    filename: Mapped[str] = mapped_column(String(160))
    digest: Mapped[str] = mapped_column(String(64),comment="完整文件 SHA-256")
    size: Mapped[int] = mapped_column(Integer,comment="字节数")
    note: Mapped[str] = mapped_column(String(500),comment="使用说明")
    content: Mapped[bytes] = mapped_column(MATERIAL_BLOB, deferred=True,comment="文件原文，按需读取")
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime, comment="替换或移除时间")


class CallbackTicketRow(Base):
    """每次实际测试调用独立登记，包括同一用例的双跑、参数化和复现。"""

    __tablename__ = "callback_tickets"
    __table_args__ = _table_args(comment="外部事件回调及单次消费记录")
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    test_case_id: Mapped[str] = mapped_column(ForeignKey("test_cases.id",ondelete="CASCADE"),index=True)
    task_id: Mapped[str] = mapped_column(String(128),comment="发起会话标识")
    execution_id: Mapped[str] = mapped_column(String(64),index=True,comment="独立 pytest 运行标识")
    status: Mapped[str] = mapped_column(String(24),default="waiting",comment="waiting/received/consumed/expired/closed")
    digest: Mapped[str] = mapped_column(String(64),default="",comment="去重用回调正文摘要")
    payload: Mapped[str] = mapped_column(MEDIUM_TEXT,default="",deferred=True,comment="加密事件正文，消费后擦除")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime,default=_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime,index=True,comment="最晚接收时间")
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime,comment="首次有效回调时间")
