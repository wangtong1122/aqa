"""项目、用户与版本。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


class UserRow(Base):
    """平台登录用户表。"""

    __tablename__ = "users"
    __table_args__ = _table_args(comment="平台用户账号")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="用户标识")
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, comment="登录用户名")
    display_name: Mapped[str] = mapped_column(String(128), comment="显示名称")
    role: Mapped[str] = mapped_column(String(24), default="qa", comment="角色：admin|qa|viewer")
    password_hash: Mapped[str] = mapped_column(String(256), comment="密码哈希（Argon2id）")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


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
    auto_confirm_repro_defect: Mapped[bool] = mapped_column(
        Boolean, default=False, comment="复现成功是否自动确认缺陷"
    )
    agent_skills: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="项目专属技能及生效环节")
    record_video_on_failure: Mapped[bool] = mapped_column(
        Boolean, default=True, comment="失败或异常时是否保留 Playwright 录屏"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class ProjectMemberRow(Base):
    """项目成员与访问权限关联表。"""

    __tablename__ = "project_members"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "user_id", name="uq_project_member"), comment="项目成员授权"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="成员授权记录标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), index=True, comment="平台用户标识"
    )
    role: Mapped[str] = mapped_column(String(24), default="qa", comment="项目内角色：owner|qa|viewer")


class AppSurfaceRow(Base):
    """项目下的“端”配置：支持多端多代码仓库（如企管端、员工端、H5、网关 API）。"""

    __tablename__ = "app_surfaces"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "code", name="uq_project_surface_code"), comment="项目系统入口（端）"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="系统入口标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    code: Mapped[str] = mapped_column(String(48), comment="端标识：web|h5|api|admin_web|emp_h5")
    name: Mapped[str] = mapped_column(String(128), comment="系统入口名称")
    kind: Mapped[str] = mapped_column(String(24), default="web", comment="端形态：web|h5|api|miniapp")
    base_url: Mapped[str] = mapped_column(String(512), default="", comment="系统入口地址")
    repo_name: Mapped[str] = mapped_column(String(128), default="", comment="仓库名称")
    repo_path: Mapped[str] = mapped_column(String(512), default="", comment="仓库路径")
    repo_git_url: Mapped[str] = mapped_column(String(512), default="", comment="仓库远程地址")
    repo_branch: Mapped[str] = mapped_column(String(128), default="main", comment="代码分支")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs", comment="仓库文档目录")
    default_auth: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="系统入口的默认认证配置")


class ProjectAccountRow(Base):
    """项目测试账号，敏感凭证经 AES-GCM 加密保存（Agent 永不可见明文）。"""

    __tablename__ = "project_accounts"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "alias", name="uq_project_account_alias"), comment="项目托管测试账号"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="测试账号标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    alias: Mapped[str] = mapped_column(String(64), comment="别名")
    role: Mapped[str] = mapped_column(String(64), default="USER", comment="测试账号角色")
    surface_code: Mapped[str] = mapped_column(String(48), default="", comment="被测端编码")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="测试账号说明")
    auth_override: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="认证配置覆盖项")
    attributes: Mapped[dict] = mapped_column(JSON, default=dict, comment="扩展属性")
    credentials_encrypted: Mapped[dict] = mapped_column(JSON, default=dict, comment="加密的测试账号凭据")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class ProjectRepoRow(Base):
    """项目关联的独立代码仓库（支持微服务多仓、前后端多仓、文档库）。"""

    __tablename__ = "project_repos"
    __table_args__ = _table_args(comment="项目关联代码仓库")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="代码仓库标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    name: Mapped[str] = mapped_column(String(128), comment="代码仓库名称")
    repo_type: Mapped[str] = mapped_column(
        String(24), default="backend", comment="代码仓库类型（backend|frontend|fullstack|docs|other）"
    )
    local_path: Mapped[str] = mapped_column(String(512), default="", comment="本地路径")
    git_url: Mapped[str] = mapped_column(String(512), default="", comment="远程仓库地址")
    branch: Mapped[str] = mapped_column(String(128), default="main", comment="分支")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs", comment="仓库文档目录")
    surface_code: Mapped[str] = mapped_column(String(48), default="", comment="被测端编码")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="代码仓库说明")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class ProjectDatabaseRow(Base):
    """被测项目只读 MySQL 数据库连接配置（密码加密存库）。"""

    __tablename__ = "project_databases"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "name", name="uq_project_db_name"), comment="项目只读业务数据库"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="数据库连接标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    name: Mapped[str] = mapped_column(String(64), comment="数据库连接名称")
    db_type: Mapped[str] = mapped_column(String(24), default="mysql", comment="数据库类型（固定 mysql）")
    host: Mapped[str] = mapped_column(String(256), default="", comment="主机地址")
    port: Mapped[int] = mapped_column(Integer, default=3306, comment="端口")
    database: Mapped[str] = mapped_column(
        String(128), default="", comment="数据库名（SQLAlchemy 自动反引号转义）"
    )
    username: Mapped[str] = mapped_column(String(128), default="", comment="数据库用户名")
    password_encrypted: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="加密的数据库密码")
    dsn_encrypted: Mapped[str] = mapped_column(
        MEDIUM_TEXT, default="", comment="兼容加密完整 DSN（及单测 SQLite 注入）"
    )
    dsn_env: Mapped[str] = mapped_column(String(128), default="", comment="数据库连接串环境变量名")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="数据库连接说明")
    max_rows: Mapped[int] = mapped_column(Integer, default=200, comment="单次查询返回行数上限")


class SurfaceContractRow(Base):
    """端间契约表：显式描述跨端交互关系（如 企管端 -> 员工端 共享的接口与数据表）。"""

    __tablename__ = "surface_contracts"
    __table_args__ = _table_args(comment="跨端交互契约")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="跨端契约标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    name: Mapped[str] = mapped_column(String(128), comment="跨端契约名称")
    source_surface: Mapped[str] = mapped_column(String(48), comment="来源端")
    target_surface: Mapped[str] = mapped_column(String(48), comment="目标端")
    shared_apis: Mapped[list] = mapped_column(JSON, default=list, comment="跨端共享接口")
    shared_tables: Mapped[list] = mapped_column(JSON, default=list, comment="跨端共享表")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="跨端契约说明")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class VersionRow(Base):
    """项目发布版本/迭代目录表。"""

    __tablename__ = "versions"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "name", name="uq_project_version_name"), comment="项目版本目录"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="项目版本标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    name: Mapped[str] = mapped_column(String(64), comment="版本名称")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="项目版本说明")
    status: Mapped[str] = mapped_column(
        String(24), default="active", comment="项目版本状态（active|released|archived）"
    )
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否为项目只读基线聚合版本")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class SourceSnapshotRow(Base):
    """版本源码快照。文件清单与源码放共享盘，数据库只保存索引和比较结果。"""

    __tablename__ = "source_snapshots"
    __table_args__ = _table_args(
        UniqueConstraint("version_id", "name", name="uq_source_version_name"),
        comment="子版本源码包",
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="源码快照标识")
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), comment="项目版本标识"
    )
    name: Mapped[str] = mapped_column(String(64), comment="源码快照名称")
    filename: Mapped[str] = mapped_column(String(255), comment="文件名")
    file_count: Mapped[int] = mapped_column(Integer, comment="纳入分析的源码文件数")
    comparison: Mapped[dict] = mapped_column(JSON, comment="对比版本、快照标识与增改删数量")
    created_by: Mapped[str] = mapped_column(String(128), comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
