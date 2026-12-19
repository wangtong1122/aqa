"""平台模型配置与工作流路由。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from aqa.db.tables import UTCDateTime

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    op.create_table(
        "model_configs",
        sa.Column("scope", sa.String(32), primary_key=True, comment="平台配置固定为 global"),
        sa.Column(
            "config_json",
            sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"),
            nullable=False,
            comment="代理、供应商、模型与路由的有序 JSON，内联密钥加密保存",
        ),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        comment="平台模型配置",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    op.drop_table("model_configs")
