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
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, comment="最后更新时间"
    )


class AuditRow(Base):
    __tablename__ = "audit_events"
    __table_args__ = _table_args(comment="管理操作与业务写入审计，不记录请求正文")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="审计事件标识")
    project_id: Mapped[str] = mapped_column(String(64), index=True, default="", comment="所属项目标识")
    actor: Mapped[str] = mapped_column(String(64), comment="请求发起账号")
    action: Mapped[str] = mapped_column(String(128), comment="请求对应的操作名称")
    target: Mapped[dict] = mapped_column(JSON, default=dict, comment="请求路径中的目标对象标识")
    status: Mapped[int] = mapped_column(Integer, comment="HTTP 响应状态码")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, index=True, comment="创建时间")


class SkillRevisionRow(Base):
    __tablename__ = "skill_revisions"
    __table_args__ = _table_args(comment="项目技能发布前的完整快照，支持按版本回滚")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="技能快照标识")
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    skills: Mapped[list] = mapped_column(JSON, comment="替换前的项目技能列表")
    replaced_by: Mapped[str] = mapped_column(String(64), comment="替换该版本的账号")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")


class UsageRow(Base):
    __tablename__ = "ai_usage_records"
    __table_args__ = _table_args(comment="单次智能体用量、成本及输入版本")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="模型用量记录标识")
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    task_id: Mapped[str] = mapped_column(String(160), index=True, comment="任务标识")
    workflow: Mapped[str] = mapped_column(String(48), comment="工作流")
    model: Mapped[str] = mapped_column(String(128), comment="使用的模型")
    tokens: Mapped[int] = mapped_column(Integer, comment="会话消耗的 Token")
    cost_usd: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="SDK 估算费用（美元），无报价时为空"
    )
    duration_ms: Mapped[int] = mapped_column(Integer, comment="执行耗时（毫秒）")
    versions: Mapped[dict] = mapped_column(JSON, comment="提示词与已挂载技能的版本指纹")
    status: Mapped[str] = mapped_column(String(32), comment="智能体执行状态")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")


class NotificationRow(Base):
    __tablename__ = "notifications"
    __table_args__ = _table_args(comment="站内通知及个人已读标记")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="通知标识")
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    recipient: Mapped[str] = mapped_column(String(64), index=True, comment="接收账号")
    message: Mapped[str] = mapped_column(String(500), comment="通知内容")
    seen: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否已读")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")


class EvaluationRow(Base):
    __tablename__ = "ai_evaluations"
    __table_args__ = _table_args(comment="固定样本评测结果，保留会话所用技能及提示指纹")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid, comment="评测记录标识")
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True, comment="所属项目标识"
    )
    usage_id: Mapped[str] = mapped_column(
        ForeignKey("ai_usage_records.id", ondelete="CASCADE"), index=True, comment="模型用量记录标识"
    )
    result: Mapped[dict] = mapped_column(JSON, comment="固定样本评测结果")
    created_by: Mapped[str] = mapped_column(String(64), comment="创建人")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, comment="创建时间")
