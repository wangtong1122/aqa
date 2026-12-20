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

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="发布决策标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    manifest_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="SET NULL"), nullable=True, comment="必测清单标识"
    )
    scope_level: Mapped[str] = mapped_column(
        String(16), default="full", comment="测试范围完整性（full|partial）"
    )
    decision: Mapped[str] = mapped_column(String(16), comment="发布门禁结论（ALLOW|WARN|BLOCK|UNASSESSED）")
    quality_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None, comment="质量分数"
    )
    checklist: Mapped[list] = mapped_column(JSON, default=list, comment="检查项")
    blocking_defect_ids: Mapped[list] = mapped_column(JSON, default=list, comment="阻断发布的缺陷标识列表")
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="摘要")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class ReportTemplateRow(Base):
    """版本测试报告 Jinja2 Markdown 模板表。"""

    __tablename__ = "report_templates"
    __table_args__ = _table_args(comment="测试报告模板")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="报告模板标识")
    project_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="所属项目标识",
    )
    name: Mapped[str] = mapped_column(String(128), comment="报告模板名称")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="报告模板说明")
    template_md: Mapped[str] = mapped_column(LONG_TEXT, comment="报告模板正文")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否默认")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class TestReportRow(Base):
    """生成的版本测试报告快照表（Markdown 与 HTML 均使用 LONGTEXT）。"""

    __tablename__ = "test_reports"
    __table_args__ = _table_args(comment="版本测试报告")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="测试报告标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    template_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("report_templates.id", ondelete="SET NULL"),
        nullable=True,
        comment="报告模板标识",
    )
    title: Mapped[str] = mapped_column(String(256), comment="测试报告标题")
    content_md: Mapped[str] = mapped_column(LONG_TEXT, comment="Markdown 正文")
    content_html: Mapped[str] = mapped_column(LONG_TEXT, comment="HTML 正文")
    stats: Mapped[dict] = mapped_column(JSON, default=dict, comment="生成报告时的测试统计快照")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class ApprovalRow(Base):
    __tablename__ = "release_approvals"
    __table_args__ = _table_args(comment="负责人对已冻结的门禁结论签核")

    decision_id: Mapped[str] = mapped_column(
        ForeignKey("release_decisions.id", ondelete="CASCADE"), primary_key=True, comment="发布决策标识"
    )
    approved: Mapped[bool] = mapped_column(Boolean, comment="负责人是否通过签核")
    comment: Mapped[str] = mapped_column(String(500), comment="签核意见")
    reviewer: Mapped[str] = mapped_column(String(64), comment="签核账号")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")
