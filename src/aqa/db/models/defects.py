"""缺陷与复验。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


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
    # 复现统计由观察记录汇总。拆分或撤销合并后需要按新的观察归属重新计算。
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
    # 独立重跑和复现原故障是两个条件。执行失败但症状不同的尝试不能计入独立复现命中数。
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
    # 原缺陷关联用例和相邻回归用例分组保存，便于区分原问题复现与修复引入的其他失败。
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


class FollowupRow(Base):
    __tablename__ = "defect_followups"
    __table_args__ = _table_args(comment="缺陷指派与跟进记录")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    defect_id: Mapped[str] = mapped_column(ForeignKey("defects.id",ondelete="CASCADE"), index=True)
    assignee: Mapped[str] = mapped_column(String(64))
    author: Mapped[str] = mapped_column(String(64))
    comment: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)
