"""配置、用量、审计与通知。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.models.common import MEDIUM_TEXT, UTCDateTime, _now, _table_args, _uuid
from aqa.db.session import Base


class ModelConfigRow(Base):
    """整份配置原子更新。使用文本保留模型顺序，避免 MySQL JSON 重排影响首个模型兜底。"""

    __tablename__ = "model_configs"
    __table_args__ = _table_args(comment="平台模型配置")

    scope: Mapped[str] = mapped_column(String(32), primary_key=True, comment="平台配置固定为 global")
    config_json: Mapped[str] = mapped_column(
        MEDIUM_TEXT, comment="代理、供应商、模型与路由的有序 JSON，内联密钥加密保存"
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, onupdate=_now)


class AuditRow(Base):
    __tablename__ = "audit_events"
    __table_args__ = _table_args(comment="管理操作与业务写入审计，不记录请求正文")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), index=True, default="")
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, index=True)


class SkillRevisionRow(Base):
    __tablename__ = "skill_revisions"
    __table_args__ = _table_args(comment="项目技能发布前的完整快照，支持按版本回滚")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    skills: Mapped[list] = mapped_column(JSON)
    replaced_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class UsageRow(Base):
    __tablename__ = "ai_usage_records"
    __table_args__ = _table_args(comment="单次智能体用量、成本及输入版本")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    task_id: Mapped[str] = mapped_column(String(160),index=True)
    workflow: Mapped[str] = mapped_column(String(48))
    model: Mapped[str] = mapped_column(String(128))
    tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float,nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    versions: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class NotificationRow(Base):
    __tablename__ = "notifications"
    __table_args__ = _table_args(comment="站内通知及个人已读标记")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    recipient: Mapped[str] = mapped_column(String(64),index=True)
    message: Mapped[str] = mapped_column(String(500))
    seen: Mapped[bool] = mapped_column(Boolean,default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)


class EvaluationRow(Base):
    __tablename__ = "ai_evaluations"
    __table_args__ = _table_args(comment="固定样本评测结果，保留会话所用技能及提示指纹")

    id: Mapped[str] = mapped_column(String(36),primary_key=True,default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id",ondelete="CASCADE"),index=True)
    usage_id: Mapped[str] = mapped_column(ForeignKey("ai_usage_records.id",ondelete="CASCADE"),index=True)
    result: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(),default=_now)
