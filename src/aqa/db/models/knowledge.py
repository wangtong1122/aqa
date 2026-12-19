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
