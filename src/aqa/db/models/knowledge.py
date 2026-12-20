"""业务规则、知识库与需求。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import LONG_TEXT, MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


class BusinessRuleRow(Base):
    """项目业务规则表（变更时联动标记关联测试用例待复审）。"""

    __tablename__ = "business_rules"
    __table_args__ = _table_args(
        UniqueConstraint("project_id", "code", name="uq_project_rule_code"), comment="项目业务规则"
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="业务规则标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    code: Mapped[str] = mapped_column(String(48), comment="规则编号，如 BR-0001")
    title: Mapped[str] = mapped_column(String(200), comment="业务规则标题")
    module: Mapped[str] = mapped_column(String(128), default="", comment="业务模块")
    surface_code: Mapped[str] = mapped_column(String(48), default="", comment="被测端编码")
    category: Mapped[str] = mapped_column(String(48), default="business", comment="分类")
    content: Mapped[str] = mapped_column(MEDIUM_TEXT, comment="正文")
    trace: Mapped[dict] = mapped_column(JSON, default=dict, comment="需求、接口和源码等溯源信息")
    status: Mapped[str] = mapped_column(String(24), default="active", comment="规则状态（active|disabled）")
    source: Mapped[str] = mapped_column(
        String(24), default="manual", comment="规则来源（manual|import|code_scan）"
    )
    version: Mapped[int] = mapped_column(Integer, default=1, comment="修订版本号")
    updated_by: Mapped[str] = mapped_column(String(64), default="", comment="修改人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class KnowledgeDocRow(Base):
    """项目知识库文档表（使用 LONGTEXT 承载大型历史文档与导出用例）。"""

    __tablename__ = "knowledge_docs"
    __table_args__ = _table_args(comment="项目知识库文档")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="知识文档标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    title: Mapped[str] = mapped_column(String(200), comment="知识文档标题")
    category: Mapped[str] = mapped_column(String(48), default="domain", comment="分类")
    content_md: Mapped[str] = mapped_column(LONG_TEXT, default="", comment="Markdown 正文")
    source_file: Mapped[str] = mapped_column(String(512), default="", comment="来源文件")
    updated_by: Mapped[str] = mapped_column(String(64), default="", comment="修改人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class RequirementRow(Base):
    """版本下的需求记录表。"""

    __tablename__ = "requirements"
    __table_args__ = _table_args(comment="版本需求文档")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="需求标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    code: Mapped[str] = mapped_column(String(48), default="", comment="需求编号")
    title: Mapped[str] = mapped_column(String(256), comment="需求标题")
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="摘要")
    acceptance_criteria_md: Mapped[str] = mapped_column(
        MEDIUM_TEXT, default="", comment="验收标准（Markdown）"
    )
    repo_doc_paths: Mapped[list] = mapped_column(JSON, default=list, comment="仓库内关联文档路径列表")
    status: Mapped[str] = mapped_column(
        String(24), default="active", comment="需求状态（draft|active|archived）"
    )
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class RequirementFileRow(Base):
    """需求附件与多格式解析产物表（使用 LONGTEXT 承载完整 Markdown）。"""

    __tablename__ = "requirement_files"
    __table_args__ = _table_args(comment="需求上传附件")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="需求附件标识")
    requirement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("requirements.id", ondelete="CASCADE"), index=True, comment="关联需求标识"
    )
    filename: Mapped[str] = mapped_column(String(256), comment="文件名")
    file_role: Mapped[str] = mapped_column(
        String(32), default="prd", comment="附件用途（prd|prototype|design|other）"
    )
    ext: Mapped[str] = mapped_column(String(16), comment="文件扩展名")
    content_type: Mapped[str] = mapped_column(String(128), default="", comment="媒体类型")
    storage_path: Mapped[str] = mapped_column(String(512), comment="存储路径")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, comment="文件字节数")
    parsed_md: Mapped[str] = mapped_column(LONG_TEXT, default="", comment="解析后的 Markdown")
    parse_status: Mapped[str] = mapped_column(
        String(24), default="parsed", comment="附件解析状态（parsed|partial|failed）"
    )
    parse_error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="解析异常")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
