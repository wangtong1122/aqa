"""按请求保存模型用量和可选的脱敏追踪信息。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from aqa.db.tables import UTCDateTime

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.create_table(
        "model_requests",
        sa.Column("request_id", sa.String(36), primary_key=True, comment="请求唯一标识"),
        sa.Column("project_id", sa.String(64), nullable=False, comment="所属项目标识，匿名请求为空字符串"),
        sa.Column("task_id", sa.String(160), nullable=False, comment="任务标识"),
        sa.Column("workflow", sa.String(64), nullable=False, comment="工作流"),
        sa.Column("model_alias", sa.String(255), nullable=False, comment="模型别名"),
        sa.Column("provider", sa.String(255), nullable=False, comment="供应商名称"),
        sa.Column(
            "upstream_model",
            sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"),
            nullable=False,
            comment="上游模型名称",
        ),
        sa.Column("endpoint", sa.String(64), nullable=False, comment="代理接口"),
        sa.Column("stream", sa.Boolean(), nullable=False, comment="是否流式响应"),
        sa.Column("status", sa.Integer(), nullable=False, comment="客户端 HTTP 状态码"),
        sa.Column(
            "outcome", sa.String(16), nullable=False, comment="调用结果（completed、failed 或 cancelled）"
        ),
        sa.Column("duration_ms", sa.BigInteger(), nullable=False, comment="请求耗时（毫秒）"),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, comment="输入 Token 数"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, comment="输出 Token 数"),
        sa.Column(
            "cache_read_input_tokens", sa.BigInteger(), nullable=True, comment="读取缓存的输入 Token 数"
        ),
        sa.Column(
            "cache_creation_input_tokens", sa.BigInteger(), nullable=True, comment="创建缓存的输入 Token 数"
        ),
        sa.Column(
            "error",
            sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"),
            nullable=True,
            comment="脱敏后的错误信息",
        ),
        sa.Column("trace", sa.JSON(none_as_null=True), nullable=True, comment="按需记录的脱敏请求与响应预览"),
        sa.Column("created_at", UTCDateTime(), nullable=False, comment="请求结束时间（UTC）"),
        comment="模型代理请求明细",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "ix_model_requests_project_id_model_alias", "model_requests", ["project_id", "model_alias"]
    )
    op.create_index("ix_model_requests_model_alias", "model_requests", ["model_alias"])
    op.create_index("ix_model_requests_task_id", "model_requests", ["task_id"])
    op.create_index("ix_model_requests_created_at", "model_requests", ["created_at"])


def downgrade() -> None:
    op.drop_table("model_requests")
