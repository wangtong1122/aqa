"""必测范围、执行与探索。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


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
    # 执行前未知参数时先用 default 占位，收到 pytest 结果后按实际参数展开清单。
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
    # 自愈产物单独记录，不能覆盖产生本次结果的原脚本版本，否则历史证据会指向新代码。
    healed_script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)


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
