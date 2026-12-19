"""报告与发布签核。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import LONG_TEXT, MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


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


class ApprovalRow(Base):
    __tablename__ = "release_approvals"
    __table_args__ = _table_args(comment="负责人对已冻结的门禁结论签核")

    decision_id: Mapped[str] = mapped_column(ForeignKey("release_decisions.id", ondelete="CASCADE"),primary_key=True)
    approved: Mapped[bool] = mapped_column(Boolean)
    comment: Mapped[str] = mapped_column(String(500))
    reviewer: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
