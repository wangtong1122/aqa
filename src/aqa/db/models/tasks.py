"""任务调度与事件。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


class AgentTaskRow(Base):
    """后台 AI 工作流任务调度与遥测记录表。"""

    __tablename__ = "agent_tasks"
    __table_args__ = _table_args(comment="后台 AI 任务记录")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="任务标识")
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("versions.id", ondelete="SET NULL"), nullable=True, comment="项目版本标识"
    )
    workflow: Mapped[str] = mapped_column(String(32), comment="工作流")
    status: Mapped[str] = mapped_column(
        String(24), default="queued", comment="任务状态（queued|running|completed|failed|cancelled）"
    )
    model: Mapped[str] = mapped_column(String(64), default="", comment="使用的模型")
    execution_mode: Mapped[str] = mapped_column(
        String(24), default="docker", comment="任务执行方式（docker|kubernetes）"
    )
    container_ref: Mapped[str] = mapped_column(String(128), default="", comment="执行容器或任务引用")
    payload: Mapped[dict] = mapped_column(JSON, default=dict, comment="任务输入参数")
    result: Mapped[dict] = mapped_column(JSON, default=dict, comment="任务产出")
    # 兼容旧任务内嵌的历史事件。新事件独立追加到 TaskEventRow，续传游标取自事件表。
    events: Mapped[list] = mapped_column(JSON, default=list, comment="旧版任务内嵌的历史事件列表")
    error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="", comment="错误信息")
    created_by: Mapped[str] = mapped_column(String(64), default="", comment="创建人")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, comment="结束时间")


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = _table_args(comment="按任务追加的执行事件与断线续传游标")

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="自增事件编号，用于断线续传"
    )
    task_id: Mapped[str] = mapped_column(
        ForeignKey("agent_tasks.id", ondelete="CASCADE"), index=True, comment="任务标识"
    )
    payload: Mapped[dict] = mapped_column(JSON, comment="单条任务事件内容")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")


class OutboxRow(Base):
    __tablename__ = "task_outbox"
    __table_args__ = _table_args(comment="MySQL 任务队列，领取时校验状态与轮次")

    task_id: Mapped[str] = mapped_column(
        ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True, comment="任务标识"
    )
    state: Mapped[str] = mapped_column(
        String(16), default="pending", index=True, comment="队列状态（pending、leased、done）"
    )
    # 重新排队会推进轮次，等待配额也可能消耗轮次。实际尝试次数应查 AttemptRow。
    generation: Mapped[int] = mapped_column(Integer, default=1, comment="任务领取轮次，用于识别过期租约")
    failures: Mapped[int] = mapped_column(
        Integer, default=0, comment="旧版投递失败次数，保留用于兼容历史记录"
    )
    # 等待领取时表示最早可执行时间，领取后表示当前租约的截止时间。
    ready_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, index=True, comment="最早可领取时间或当前租约截止时间"
    )
    error: Mapped[str] = mapped_column(String(200), default="", comment="最近一次调度错误")


class AttemptRow(Base):
    __tablename__ = "task_attempts"
    __table_args__ = _table_args(comment="任务执行租约和恢复记录")

    task_id: Mapped[str] = mapped_column(
        ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True, comment="任务标识"
    )
    generation: Mapped[int] = mapped_column(
        Integer, primary_key=True, comment="任务领取轮次，用于识别过期租约"
    )
    worker: Mapped[str] = mapped_column(String(128), comment="领取任务的实例")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="开始时间")
    heartbeat: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="最近心跳时间")
    note: Mapped[str] = mapped_column(String(255), default="", comment="租约处理说明")


class QuotaRow(Base):
    __tablename__ = "resource_quotas"
    __table_args__ = _table_args(comment="全局、项目和模型并发上限")

    scope: Mapped[str] = mapped_column(
        String(150), primary_key=True, comment="并发限制范围（全局、项目或模型）"
    )
    capacity: Mapped[int] = mapped_column(Integer, comment="并发上限")


class ScheduleRow(Base):
    __tablename__ = "task_schedules"
    __table_args__ = _table_args(comment="按上海时区执行的定时测试计划")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="定时计划标识")
    version_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), index=True, comment="项目版本标识"
    )
    cron: Mapped[str] = mapped_column(String(100), comment="上海时区五段调度表达式")
    created_by: Mapped[str] = mapped_column(String(64), comment="创建人")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    next_run: Mapped[datetime] = mapped_column(UTCDateTime(), index=True, comment="下次触发时间")
    last_task: Mapped[str] = mapped_column(String(36), default="", comment="上次发起的任务标识")
    note: Mapped[str] = mapped_column(String(120), default="", comment="最近调度说明")
