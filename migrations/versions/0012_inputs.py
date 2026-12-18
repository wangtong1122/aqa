"""用例物料、数据模板与外部回调。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from aqa.db.tables import UTCDateTime

revision = "0012"
down_revision = "0011"


def upgrade():
    common = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci", "mysql_engine": "InnoDB"}
    op.create_table(
        "case_materials",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "test_case_id",
            sa.String(36),
            sa.ForeignKey("test_cases.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("filename", sa.String(160), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("note", sa.String(500), nullable=False),
        sa.Column("content", sa.LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql"), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("retired_at", UTCDateTime()),
        comment="人工测试物料与数据模板的不可变修订",
        **common,
    )
    op.create_table(
        "callback_tickets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "test_case_id",
            sa.String(36),
            sa.ForeignKey("test_cases.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("execution_id", sa.String(64), nullable=False, index=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False, index=True),
        sa.Column("received_at", UTCDateTime()),
        comment="外部事件回调及单次消费记录",
        **common,
    )


def downgrade():
    op.drop_table("callback_tickets")
    op.drop_table("case_materials")
