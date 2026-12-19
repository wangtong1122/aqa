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

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    workflow: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="queued", comment="queued|running|completed|failed|cancelled")
    model: Mapped[str] = mapped_column(String(64), default="")
    execution_mode: Mapped[str] = mapped_column(String(24), default="docker", comment="docker|kubernetes")
    container_ref: Mapped[str] = mapped_column(String(128), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    # 兼容旧任务内嵌的历史事件。新事件独立追加到 TaskEventRow，续传游标取自事件表。
    events: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(MEDIUM_TEXT, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = _table_args(comment="按任务追加的执行事件与断线续传游标")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class OutboxRow(Base):
    __tablename__ = "task_outbox"
    __table_args__ = _table_args(comment="MySQL 任务队列，领取时校验状态与轮次")

    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # 重新排队会推进轮次，等待配额也可能消耗轮次。实际尝试次数应查 AttemptRow。
    generation: Mapped[int] = mapped_column(Integer, default=1)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    # 等待领取时表示最早可执行时间，领取后表示当前租约的截止时间。
    ready_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, index=True)
    error: Mapped[str] = mapped_column(String(200), default="")


class AttemptRow(Base):
    __tablename__ = "task_attempts"
    __table_args__ = _table_args(comment="任务执行租约和恢复记录")

    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    worker: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    heartbeat: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    note: Mapped[str] = mapped_column(String(255), default="")


class QuotaRow(Base):
    __tablename__ = "resource_quotas"
    __table_args__ = _table_args(comment="全局、项目和模型并发上限")

    scope: Mapped[str] = mapped_column(String(150), primary_key=True)
    capacity: Mapped[int] = mapped_column(Integer)


class ScheduleRow(Base):
    __tablename__ = "task_schedules"
    __table_args__ = _table_args(comment="按上海时区执行的定时测试计划")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    cron: Mapped[str] = mapped_column(String(100))
    created_by: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    last_task: Mapped[str] = mapped_column(String(36), default="")
    note: Mapped[str] = mapped_column(String(120), default="")
