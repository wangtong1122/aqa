"""coverage_fix_verify_and_evidence

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-17 11:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from aqa.db.tables import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEDIUM_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql")
_MYSQL_OPTS = {
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_unicode_ci",
    "mysql_engine": "InnoDB",
}


def upgrade() -> None:
    """新增 defect_verifications 表，并扩展 defects、projects、test_runs 与 exploration_sessions 字段。"""
    op.create_table(
        "defect_verifications",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("defect_id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("version_id", sa.String(length=36), nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=True),
        sa.Column("manifest_id", sa.String(length=36), nullable=True),
        sa.Column("fix_build_id", sa.String(length=128), nullable=False),
        sa.Column("baseline_build_id", sa.String(length=128), nullable=False),
        sa.Column("environment", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, comment="running|passed|failed|blocked"),
        sa.Column("original_assertion_id", sa.String(length=64), nullable=False),
        sa.Column("retest_case_ids", sa.JSON(), nullable=True),
        sa.Column("regression_case_ids", sa.JSON(), nullable=True),
        sa.Column("summary", _MEDIUM_TEXT, nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("triggered_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["defect_id"], ["defects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["test_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["manifest_id"], ["run_manifests.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        comment="缺陷修复验证记录",
        **_MYSQL_OPTS,
    )
    with op.batch_alter_table("defect_verifications", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_defect_verifications_defect_id"), ["defect_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_defect_verifications_project_id"), ["project_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_defect_verifications_version_id"), ["version_id"], unique=False)

    with op.batch_alter_table("defects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "fix_build_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="待复测或已修复的构建标识",
            )
        )
        batch_op.add_column(
            sa.Column(
                "verified_build_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="最近一次复测通过的构建标识",
            )
        )
        batch_op.add_column(
            sa.Column(
                "verification_status",
                sa.String(length=24),
                nullable=False,
                server_default="",
                comment="复测状态：''|pending_retest|verified|reopened|blocked|exception_closed",
            )
        )
        batch_op.add_column(
            sa.Column(
                "close_reason",
                _MEDIUM_TEXT,
                nullable=True,
                comment="未复测手动例外关闭原因",
            )
        )
        batch_op.add_column(
            sa.Column(
                "reopen_count",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="修复复测失败重开次数",
            )
        )

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "record_video_on_failure",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
                comment="失败或异常时是否保留 Playwright 录屏",
            )
        )

    with op.batch_alter_table("test_runs", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "artifacts_meta",
                sa.JSON(),
                nullable=True,
                comment="录屏与 Trace 产物元数据",
            )
        )

    with op.batch_alter_table("exploration_sessions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "artifacts_meta",
                sa.JSON(),
                nullable=True,
                comment="录屏与 Trace 产物元数据",
            )
        )


def downgrade() -> None:
    """回滚 0004 迁移。"""
    with op.batch_alter_table("exploration_sessions", schema=None) as batch_op:
        batch_op.drop_column("artifacts_meta")

    with op.batch_alter_table("test_runs", schema=None) as batch_op:
        batch_op.drop_column("artifacts_meta")

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_column("record_video_on_failure")

    with op.batch_alter_table("defects", schema=None) as batch_op:
        batch_op.drop_column("reopen_count")
        batch_op.drop_column("close_reason")
        batch_op.drop_column("verification_status")
        batch_op.drop_column("verified_build_id")
        batch_op.drop_column("fix_build_id")

    with op.batch_alter_table("defect_verifications", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_defect_verifications_version_id"))
        batch_op.drop_index(batch_op.f("ix_defect_verifications_project_id"))
        batch_op.drop_index(batch_op.f("ix_defect_verifications_defect_id"))
    op.drop_table("defect_verifications")
