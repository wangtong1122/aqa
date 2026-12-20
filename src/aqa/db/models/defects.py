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

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="缺陷标识")
    code: Mapped[str] = mapped_column(String(48), index=True, comment="缺陷编号，如 DEF-0001")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    requirement_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, comment="关联需求标识"
    )
    test_case_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, comment="关联用例标识"
    )
    source_run_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("test_runs.id", ondelete="SET NULL"),
        nullable=True,
        comment="发现缺陷的执行批次标识",
    )
    title: Mapped[str] = mapped_column(String(300), comment="缺陷标题")
    severity: Mapped[str] = mapped_column(
        String(24), default="major", comment="缺陷严重程度（critical|major|minor|trivial）"
    )
    defect_type: Mapped[str] = mapped_column(String(64), default="其他", comment="缺陷类别")
    status: Mapped[str] = mapped_column(
        String(24),
        default="pending_confirm",
        comment="缺陷处理状态（pending_confirm|open|closed|rejected_fp）",
    )
    steps: Mapped[list] = mapped_column(JSON, default=list, comment="缺陷复现步骤")
    expected: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="预期结果")
    actual: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="实际结果")
    root_cause: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="根因")
    evidence: Mapped[list] = mapped_column(JSON, default=list, comment="执行证据")
    # 复现统计由观察记录汇总。拆分或撤销合并后需要按新的观察归属重新计算。
    repro_count: Mapped[int] = mapped_column(Integer, default=0, comment="成功复现次数")
    repro_total: Mapped[int] = mapped_column(Integer, default=0, comment="尝试复现次数")
    fingerprint: Mapped[str] = mapped_column(String(128), default="", index=True, comment="归一化故障指纹")
    build_id: Mapped[str] = mapped_column(String(128), default="", comment="发现缺陷的构建标识")
    fix_build_id: Mapped[str] = mapped_column(String(128), default="", comment="待复测或已修复的构建标识")
    verified_build_id: Mapped[str] = mapped_column(
        String(128), default="", comment="最近一次复测通过的构建标识"
    )
    verification_status: Mapped[str] = mapped_column(
        String(24),
        default="",
        comment="复测状态：''|pending_retest|verified|reopened|blocked|exception_closed",
    )
    close_reason: Mapped[str | None] = mapped_column(
        MEDIUM_TEXT, nullable=True, default="", comment="未复测手动例外关闭原因"
    )
    reopen_count: Mapped[int] = mapped_column(Integer, default=0, comment="修复复测失败重开次数")
    related_defect_ids: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list, comment="弱匹配可能相关缺陷 ID 列表"
    )
    source_kind: Mapped[str] = mapped_column(String(24), default="executable", comment="来源类别")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict, comment="创建人")
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="确认人")
    closed_by: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="关闭人")
    review_note: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="评审备注")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class DefectObservationRow(Base):
    """缺陷独立观察与复现尝试记录表（按唯一 `attempt_id` 幂等聚合）。"""

    __tablename__ = "defect_observations"
    __table_args__ = _table_args(comment="缺陷观察与复现记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="缺陷观察记录标识")
    defect_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True, comment="关联缺陷标识"
    )
    attempt_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, comment="唯一尝试标识")
    test_case_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("test_cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联用例标识",
    )
    run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True, comment="执行批次标识"
    )
    build_id: Mapped[str] = mapped_column(String(128), default="", comment="被测构建号")
    surface: Mapped[str] = mapped_column(String(48), default="", comment="被测端")
    source_kind: Mapped[str] = mapped_column(String(24), default="executable", comment="来源类别")
    outcome: Mapped[str] = mapped_column(
        String(24),
        default="failed",
        comment="本次观察结果（failed|passed|error|timeout|skipped|different_assertion）",
    )
    assertion_id: Mapped[str] = mapped_column(String(64), default="", comment="断言标识")
    diff_type: Mapped[str] = mapped_column(String(64), default="", comment="差异类型")
    fingerprint: Mapped[str] = mapped_column(String(128), default="", index=True, comment="去重指纹")
    # 独立重跑和复现原故障是两个条件。执行失败但症状不同的尝试不能计入独立复现命中数。
    is_independent_repro: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否独立复现")
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否已验证")
    matched_primary: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否匹配原始问题")
    title: Mapped[str] = mapped_column(String(300), default="", comment="缺陷观察记录标题")
    defect_type: Mapped[str] = mapped_column(String(64), default="", comment="缺陷类别")
    steps: Mapped[list] = mapped_column(JSON, default=list, comment="缺陷复现步骤")
    expected: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="预期结果")
    actual: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="实际结果")
    root_cause: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="根因")
    evidence: Mapped[list] = mapped_column(JSON, default=list, comment="执行证据")
    merged_from_defect_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="合并前的来源缺陷标识"
    )
    created_by: Mapped[dict] = mapped_column(JSON, default=dict, comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class DefectCaseLinkRow(Base):
    """缺陷与测试用例多对多关联表。"""

    __tablename__ = "defect_case_links"
    __table_args__ = _table_args(
        UniqueConstraint("defect_id", "test_case_id", name="uq_defect_case_link"),
        comment="缺陷与用例关联",
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_uuid, comment="缺陷与用例关联记录标识"
    )
    defect_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True, comment="关联缺陷标识"
    )
    test_case_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True, comment="关联用例标识"
    )
    relation: Mapped[str] = mapped_column(
        String(24), default="primary", comment="缺陷与用例的关联类型（primary|linked|split）"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class DefectVerificationRow(Base):
    """缺陷修复验证（复测）执行记录表。"""

    __tablename__ = "defect_verifications"
    __table_args__ = _table_args(comment="缺陷修复验证记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="修复验证记录标识")
    defect_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("defects.id", ondelete="CASCADE"), index=True, comment="关联缺陷标识"
    )
    project_id: Mapped[str] = mapped_column(String(64), index=True, comment="所属项目标识")
    version_id: Mapped[str] = mapped_column(String(36), index=True, comment="项目版本标识")
    run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True, comment="执行批次标识"
    )
    manifest_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="SET NULL"), nullable=True, comment="必测清单标识"
    )
    fix_build_id: Mapped[str] = mapped_column(String(128), default="", comment="修复构建号")
    baseline_build_id: Mapped[str] = mapped_column(String(128), default="", comment="基线构建号")
    environment: Mapped[str] = mapped_column(String(64), default="default", comment="被测环境")
    status: Mapped[str] = mapped_column(
        String(24), default="running", comment="修复验证状态（running|passed|failed|blocked）"
    )
    original_assertion_id: Mapped[str] = mapped_column(String(64), default="", comment="原始断言标识")
    # 原缺陷关联用例和相邻回归用例分组保存，便于区分原问题复现与修复引入的其他失败。
    retest_case_ids: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list, comment="复测用例标识列表"
    )
    regression_case_ids: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list, comment="回归用例标识列表"
    )
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="摘要")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict, comment="执行证据")
    triggered_by: Mapped[str] = mapped_column(String(64), default="", comment="触发人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, comment="结束时间")


class DefectPatternRow(Base):
    """质量进化中心：缺陷模式库（历史错题本，反哺用例生成与评审清单）。"""

    __tablename__ = "defect_patterns"
    __table_args__ = _table_args(comment="缺陷避坑模式库")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="缺陷模式标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    title: Mapped[str] = mapped_column(String(200), comment="缺陷模式标题")
    defect_type: Mapped[str] = mapped_column(String(64), default="其他", comment="缺陷类别")
    severity: Mapped[str] = mapped_column(String(24), default="major", comment="缺陷严重程度")
    symptom: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="问题现象")
    root_cause_pattern: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="根因模式")
    prevention_rule: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="预防复发的规则")
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1, comment="出现次数")
    linked_defect_ids: Mapped[list] = mapped_column(JSON, default=list, comment="关联缺陷标识列表")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class FollowupRow(Base):
    __tablename__ = "defect_followups"
    __table_args__ = _table_args(comment="缺陷指派与跟进记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="缺陷跟进记录标识")
    defect_id: Mapped[str] = mapped_column(
        ForeignKey("defects.id", ondelete="CASCADE"), index=True, comment="关联缺陷标识"
    )
    assignee: Mapped[str] = mapped_column(String(64), comment="跟进人")
    author: Mapped[str] = mapped_column(String(64), comment="记录作者")
    comment: Mapped[str] = mapped_column(String(500), comment="缺陷跟进意见")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")
