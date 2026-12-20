"""用例、评审、脚本与输入。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import LONG_TEXT, MATERIAL_BLOB, MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


class ReviewChecklistRow(Base):
    """自定义用例评审规则与检查清单（写入 AI 用例评审 Prompt）。"""

    __tablename__ = "review_checklists"
    __table_args__ = _table_args(comment="用例评审检查清单")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="评审清单标识")
    project_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="所属项目标识",
    )
    name: Mapped[str] = mapped_column(String(128), comment="评审清单名称")
    description: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="评审清单说明")
    prompt_instructions: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="提示词补充要求")
    items: Mapped[list] = mapped_column(JSON, default=list, comment="评审检查项列表")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否默认")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class TestCaseRow(Base):
    """测试用例主表（审核生效后通过 `locked_hash` 锁定预期）。"""

    __tablename__ = "test_cases"
    __table_args__ = _table_args(comment="测试用例")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="用例标识")
    code: Mapped[str] = mapped_column(String(48), index=True, comment="用例编号，如 TP-PROJ-0001")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    requirement_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("requirements.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联需求标识",
    )
    title: Mapped[str] = mapped_column(String(300), comment="用例标题")
    module: Mapped[str] = mapped_column(String(128), default="", comment="业务模块")
    dimension: Mapped[str] = mapped_column(String(32), default="functional", comment="测试维度")
    priority: Mapped[str] = mapped_column(String(8), default="P1", comment="优先级")
    kinds: Mapped[list] = mapped_column(JSON, default=list, comment="用例类型列表")
    surfaces: Mapped[list] = mapped_column(JSON, default=list, comment="涉及的端")
    actor: Mapped[str] = mapped_column(String(64), default="", comment="主要执行角色")
    actors: Mapped[list] = mapped_column(JSON, default=list, comment="参与角色")
    preconditions: Mapped[list] = mapped_column(JSON, default=list, comment="前置条件")
    setup_steps: Mapped[list] = mapped_column(JSON, default=list, comment="准备步骤")
    steps: Mapped[list] = mapped_column(JSON, default=list, comment="用例执行步骤")
    teardown_steps: Mapped[list] = mapped_column(JSON, default=list, comment="清理步骤")
    expectations: Mapped[list] = mapped_column(JSON, default=list, comment="预期检查点")
    rule_ids: Mapped[list] = mapped_column(JSON, default=list, comment="关联业务规则标识列表")
    trace: Mapped[dict] = mapped_column(JSON, default=dict, comment="需求、接口和源码等溯源信息")
    rationale: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="用例设计依据")
    status: Mapped[str] = mapped_column(String(24), default="in_review", comment="用例评审与生效状态")
    # 子版本回归池与项目基线池独立维护。加入前者不会自动把用例加入跨版本的核心回归。
    in_regression: Mapped[bool] = mapped_column(
        Boolean, default=False, index=True, comment="是否纳入当前版本的回归池"
    )
    baseline_regression: Mapped[bool] = mapped_column(
        Boolean, default=False, index=True, comment="是否纳入项目基线核心回归池"
    )
    regression_kind: Mapped[str] = mapped_column(String(16), default="api", comment="回归类型")
    version: Mapped[int] = mapped_column(Integer, default=1, comment="用例修订版本号")
    locked_hash: Mapped[str | None] = mapped_column(
        String(128), nullable=True, comment="评审后锁定的用例预期哈希"
    )
    review_feedback: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="评审反馈")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict, comment="创建人")
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="评审人")
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, comment="评审时间")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, comment="最后更新时间"
    )


class TestReviewRow(Base):
    """AI 用例评审报告记录表（`requirement_id` 可空以支持无需求自主评审）。"""

    __tablename__ = "test_reviews"
    __table_args__ = _table_args(comment="用例评审记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="用例评审标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    requirement_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("requirements.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联需求标识",
    )
    checklist_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("review_checklists.id", ondelete="SET NULL"),
        nullable=True,
        comment="评审清单标识",
    )
    model: Mapped[str] = mapped_column(String(64), default="", comment="使用的模型")
    summary: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="用例评审摘要")
    items: Mapped[list] = mapped_column(JSON, default=list, comment="逐项评审结果")
    missing_scenarios: Mapped[list] = mapped_column(JSON, default=list, comment="缺失的场景")
    status: Mapped[str] = mapped_column(String(24), default="completed", comment="评审任务状态")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class TestScriptRow(Base):
    """自动化测试脚本版本表（`source_code` 使用 LONGTEXT）。"""

    __tablename__ = "test_scripts"
    __table_args__ = _table_args(comment="自动化测试脚本")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="脚本标识")
    test_case_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True, comment="关联用例标识"
    )
    # test_case_version 标识生成时依据的用例修订。脚本自身的 version 可在用例不变时继续递增。
    test_case_version: Mapped[int] = mapped_column(Integer, default=1, comment="用例版本号")
    expected_hash: Mapped[str] = mapped_column(String(128), default="", comment="生成/保存时的用例预期哈希")
    script_hash: Mapped[str] = mapped_column(String(128), default="", comment="脚本源码 SHA-256")
    kind: Mapped[str] = mapped_column(
        String(24), default="executable", comment="脚本类型（executable|regression_api）"
    )
    version: Mapped[int] = mapped_column(Integer, default=1, comment="脚本版本号")
    filename: Mapped[str] = mapped_column(String(200), comment="文件名")
    source_code: Mapped[str] = mapped_column(LONG_TEXT, comment="脚本源码")
    assertions: Mapped[list] = mapped_column(JSON, default=list, comment="断言集合")
    verification_status: Mapped[str] = mapped_column(
        String(24), default="passed", comment="脚本验证状态（passed|product_defect|unverified）"
    )
    verification_note: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="验证说明")
    change_reason: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="变更原因")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict, comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")


class CaseMaterialRow(Base):
    """同名替换只停用旧记录。历史批次仍能按 ID 找到当时的内容。"""

    __tablename__ = "case_materials"
    __table_args__ = _table_args(comment="人工测试物料与数据模板的不可变修订")
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="物料修订标识")
    test_case_id: Mapped[str] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), index=True, comment="关联用例标识"
    )
    filename: Mapped[str] = mapped_column(String(160), comment="文件名")
    digest: Mapped[str] = mapped_column(String(64), comment="完整文件 SHA-256")
    size: Mapped[int] = mapped_column(Integer, comment="字节数")
    note: Mapped[str] = mapped_column(String(500), comment="使用说明")
    content: Mapped[bytes] = mapped_column(MATERIAL_BLOB, deferred=True, comment="文件原文，按需读取")
    created_by: Mapped[str] = mapped_column(String(128), comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime, comment="替换或移除时间")


class CallbackTicketRow(Base):
    """每次实际测试调用独立登记，包括同一用例的双跑、参数化和复现。"""

    __tablename__ = "callback_tickets"
    __table_args__ = _table_args(comment="外部事件回调及单次消费记录")
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="回调凭证标识")
    test_case_id: Mapped[str] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), index=True, comment="关联用例标识"
    )
    task_id: Mapped[str] = mapped_column(String(128), comment="发起会话标识")
    execution_id: Mapped[str] = mapped_column(String(64), index=True, comment="独立 pytest 运行标识")
    status: Mapped[str] = mapped_column(
        String(24), default="waiting", comment="回调状态（waiting/received/consumed/expired/closed）"
    )
    digest: Mapped[str] = mapped_column(String(64), default="", comment="去重用回调正文摘要")
    payload: Mapped[str] = mapped_column(
        MEDIUM_TEXT, default="", deferred=True, comment="加密事件正文，消费后擦除"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="创建时间")
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True, comment="最晚接收时间")
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime, comment="首次有效回调时间")
