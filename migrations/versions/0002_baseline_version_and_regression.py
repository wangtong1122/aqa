"""baseline_version_and_regression

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-17 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 versions 增加 is_baseline 列，为 test_cases 增加 baseline_regression 列及索引。"""
    with op.batch_alter_table("versions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "is_baseline",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="是否为项目只读基线聚合版本",
            )
        )

    with op.batch_alter_table("test_cases", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "baseline_regression",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="是否纳入项目基线核心回归池",
            )
        )
        batch_op.create_index(
            batch_op.f("ix_test_cases_baseline_regression"),
            ["baseline_regression"],
            unique=False,
        )


def downgrade() -> None:
    """回滚 is_baseline 与 baseline_regression 列。"""
    with op.batch_alter_table("test_cases", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_test_cases_baseline_regression"))
        batch_op.drop_column("baseline_regression")

    with op.batch_alter_table("versions", schema=None) as batch_op:
        batch_op.drop_column("is_baseline")
