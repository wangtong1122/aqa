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

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="必测清单标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    scope_type: Mapped[str] = mapped_column(
        String(24),
        default="version",
        comment="测试范围类型（version|requirement|regression|baseline_regression|custom）",
    )
    scope_level: Mapped[str] = mapped_column(
        String(16), default="full", comment="测试范围完整性（full|partial）"
    )
    build_id: Mapped[str] = mapped_column(String(128), default="", comment="被测构建号")
    environment: Mapped[str] = mapped_column(String(64), default="default", comment="被测环境")
    requirement_ids: Mapped[list] = mapped_column(JSON, default=list, comment="需求标识列表")
    include_regression: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否包含回归")
    status: Mapped[str] = mapped_column(
        String(24), default="frozen", comment="必测清单状态（frozen|running|completed|blocked|failed）"
    )
    summary: Mapped[dict] = mapped_column(JSON, default=dict, comment="必测范围与条目统计")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class RunManifestItemRow(Base):
    """必测清单条目快照表（按用例与参数组合键唯一）。"""

    __tablename__ = "run_manifest_items"
    __table_args__ = _table_args(
        UniqueConstraint("manifest_id", "test_case_id", "param_key", name="uq_manifest_case_param"),
        comment="必测清单条目",
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="必测清单条目标识")
    manifest_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("run_manifests.id", ondelete="CASCADE"), index=True, comment="必测清单标识"
    )
    test_case_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True, comment="关联用例标识"
    )
    requirement_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, comment="关联需求标识"
    )
    requirement_updated_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, comment="冻结清单时的需求更新时间"
    )
    test_case_code: Mapped[str] = mapped_column(String(48), default="", comment="用例编码")
    priority: Mapped[str] = mapped_column(String(8), default="P1", comment="优先级")
    case_status: Mapped[str] = mapped_column(String(24), default="in_review", comment="用例状态")
    test_case_version: Mapped[int] = mapped_column(Integer, default=1, comment="用例版本号")
    expected_hash: Mapped[str] = mapped_column(String(128), default="", comment="用例预期哈希")
    script_version: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="脚本版本号")
    script_hash: Mapped[str] = mapped_column(String(128), default="", comment="脚本内容摘要")
    script_status: Mapped[str] = mapped_column(
        String(24), default="missing", comment="脚本就绪状态（ready|product_defect|unverified|missing|stale）"
    )
    # 执行前未知参数时先用 default 占位，收到 pytest 结果后按实际参数展开清单。
    param_key: Mapped[str] = mapped_column(String(128), default="default", comment="参数组合唯一键")
    origin: Mapped[str] = mapped_column(
        String(24), default="scope", comment="用例纳入清单的来源（scope|regression|supplemented）"
    )
    is_mandatory: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否必测")
    execution_status: Mapped[str] = mapped_column(
        String(24),
        default="planned",
        comment="条目执行状态（planned|ready|passed|failed|error|skipped|blocked|stale|unverified）",
    )
    reason_code: Mapped[str] = mapped_column(String(64), default="", comment="原因码")
    reason_detail: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="具体原因")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class TestRunRow(Base):
    """测试执行批次表。"""

    __tablename__ = "test_runs"
    __table_args__ = _table_args(comment="测试执行批次")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="执行批次标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    manifest_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("run_manifests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="必测清单标识",
    )
    build_id: Mapped[str] = mapped_column(String(128), default="", comment="被测构建号")
    environment: Mapped[str] = mapped_column(String(64), default="default", comment="被测环境")
    kind: Mapped[str] = mapped_column(
        String(24), default="requirement", comment="执行批次类型（requirement|regression|repro|trial）"
    )
    scope: Mapped[dict] = mapped_column(JSON, default=dict, comment="本次执行的测试范围")
    status: Mapped[str] = mapped_column(
        String(24), default="running", comment="批次执行状态（queued|running|completed|failed）"
    )
    model: Mapped[str] = mapped_column(String(64), default="", comment="使用的模型")
    summary: Mapped[dict] = mapped_column(JSON, default=dict, comment="执行结果汇总")
    artifacts_meta: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, default=dict, comment="录屏与 Trace 产物元数据"
    )
    triggered_by: Mapped[str] = mapped_column(String(64), default="", comment="触发人")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, comment="结束时间")


class TestResultRow(Base):
    """单条用例执行明细与失败分诊记录表。"""

    __tablename__ = "test_results"
    __table_args__ = _table_args(comment="测试用例执行结果")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="用例执行结果标识")
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), index=True, comment="执行批次标识"
    )
    manifest_item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("run_manifest_items.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="必测清单条目标识",
    )
    test_case_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("test_cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联用例标识",
    )
    test_case_code: Mapped[str] = mapped_column(String(48), default="", comment="用例编码")
    test_case_version: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="执行时的用例版本号"
    )
    locked_hash: Mapped[str] = mapped_column(String(128), default="", comment="执行时的预期哈希")
    script_version: Mapped[int] = mapped_column(Integer, default=1, comment="脚本版本号")
    script_hash: Mapped[str] = mapped_column(String(128), default="", comment="执行时的脚本 SHA-256")
    param_key: Mapped[str] = mapped_column(String(128), default="default", comment="参数组合唯一键")
    is_valid_for_gate: Mapped[bool] = mapped_column(
        Boolean, default=True, comment="是否可计入发布门禁（需命中必测断言且非试跑）"
    )
    outcome: Mapped[str] = mapped_column(String(16), comment="用例执行结果（passed|failed|error|skipped）")
    duration_s: Mapped[float] = mapped_column(Float, default=0.0, comment="用时（秒）")
    expectation_results: Mapped[list] = mapped_column(JSON, default=list, comment="检查点执行明细")
    cleanup_results: Mapped[list] = mapped_column(JSON, default=list, comment="测试数据清理结果")
    evidence: Mapped[list] = mapped_column(JSON, default=list, comment="执行证据")
    error_message: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="错误信息")
    diagnosis_category: Mapped[str] = mapped_column(String(32), default="", comment="失败归因分类")
    diagnosis_reasoning: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="归因依据")
    # 自愈产物单独记录，不能覆盖产生本次结果的原脚本版本，否则历史证据会指向新代码。
    healed_script_version: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="自动修复后的脚本版本号"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class ExplorationSessionRow(Base):
    """AI 自主探索测试会话（含步进截图时间线、访问路由、发现缺陷与沉淀用例）。"""

    __tablename__ = "exploration_sessions"
    __table_args__ = _table_args(comment="AI 自主探索会话")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="探索会话标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    requirement_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, comment="关联需求标识"
    )
    title: Mapped[str] = mapped_column(String(200), comment="探索会话标题")
    charter: Mapped[str] = mapped_column(MEDIUM_TEXT, comment="探索目标")
    persona: Mapped[str] = mapped_column(String(48), default="security_auditor", comment="探索视角")
    surface_code: Mapped[str] = mapped_column(String(48), default="web", comment="被测端编码")
    actor: Mapped[str] = mapped_column(String(64), default="", comment="执行角色")
    start_path: Mapped[str] = mapped_column(String(256), default="/", comment="起始路径")
    max_steps: Mapped[int] = mapped_column(Integer, default=20, comment="探索步数上限")
    allow_destructive: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否允许破坏性操作")
    status: Mapped[str] = mapped_column(
        String(24), default="running", comment="探索会话状态（running|completed|failed）"
    )
    model: Mapped[str] = mapped_column(String(64), default="", comment="使用的模型")
    task_id: Mapped[str] = mapped_column(String(36), default="", comment="任务标识")
    steps_executed: Mapped[int] = mapped_column(Integer, default=0, comment="已执行步数")
    pages_visited: Mapped[list] = mapped_column(JSON, default=list, comment="访问过的页面")
    step_logs: Mapped[list] = mapped_column(JSON, default=list, comment="逐步操作与观测记录")
    defect_ids: Mapped[list] = mapped_column(JSON, default=list, comment="缺陷标识列表")
    test_case_ids: Mapped[list] = mapped_column(JSON, default=list, comment="用例标识列表")
    artifacts_meta: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, default=dict, comment="录屏与 Trace 产物元数据"
    )
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="探索结果摘要")
    error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="错误信息")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, comment="结束时间")
