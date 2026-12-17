"""trustworthy_quality_gates

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-17 01:05:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from aqa.db.tables import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEDIUM_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql")
_MYSQL_OPTS = {
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_unicode_ci",
    "mysql_engine": "InnoDB",
}


def upgrade() -> None:
    """新增必测清单表、缺陷观察/关联表，并扩展脚本、执行、结果、门禁与缺陷字段。"""
    op.create_table(
        "run_manifests",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("version_id", sa.String(length=36), nullable=False),
        sa.Column(
            "scope_type",
            sa.String(length=24),
            nullable=False,
            comment="version|requirement|regression|baseline_regression|custom",
        ),
        sa.Column("scope_level", sa.String(length=16), nullable=False, comment="full|partial"),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("environment", sa.String(length=64), nullable=False),
        sa.Column("requirement_ids", sa.JSON(), nullable=False),
        sa.Column("include_regression", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(length=24), nullable=False, comment="frozen|running|completed|blocked|failed"),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["version_id"], ["versions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        comment="不可变必测清单",
        **_MYSQL_OPTS,
    )
    with op.batch_alter_table("run_manifests", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_run_manifests_project_id"), ["project_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_run_manifests_version_id"), ["version_id"], unique=False)

    op.create_table(
        "run_manifest_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("manifest_id", sa.String(length=36), nullable=False),
        sa.Column("test_case_id", sa.String(length=36), nullable=False),
        sa.Column("requirement_id", sa.String(length=36), nullable=True),
        sa.Column("requirement_updated_at", UTCDateTime(), nullable=True),
        sa.Column("test_case_code", sa.String(length=48), nullable=False),
        sa.Column("priority", sa.String(length=8), nullable=False),
        sa.Column("case_status", sa.String(length=24), nullable=False),
        sa.Column("test_case_version", sa.Integer(), nullable=False),
        sa.Column("expected_hash", sa.String(length=128), nullable=False),
        sa.Column("script_version", sa.Integer(), nullable=True),
        sa.Column("script_hash", sa.String(length=128), nullable=False),
        sa.Column(
            "script_status",
            sa.String(length=24),
            nullable=False,
            comment="ready|product_defect|unverified|missing|stale",
        ),
        sa.Column("param_key", sa.String(length=128), nullable=False),
        sa.Column("origin", sa.String(length=24), nullable=False, comment="scope|regression|supplemented"),
        sa.Column("is_mandatory", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "execution_status",
            sa.String(length=24),
            nullable=False,
            comment="planned|ready|passed|failed|error|skipped|blocked|stale|unverified",
        ),
        sa.Column("reason_code", sa.String(length=64), nullable=False),
        sa.Column("reason_detail", _MEDIUM_TEXT, nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["manifest_id"], ["run_manifests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requirement_id"], ["requirements.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["test_case_id"], ["test_cases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("manifest_id", "test_case_id", "param_key", name="uq_manifest_case_param"),
        comment="必测清单条目",
        **_MYSQL_OPTS,
    )
    with op.batch_alter_table("run_manifest_items", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_run_manifest_items_manifest_id"), ["manifest_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_run_manifest_items_test_case_id"), ["test_case_id"], unique=False)

    op.create_table(
        "defect_observations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("defect_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=128), nullable=False, comment="唯一尝试标识"),
        sa.Column("test_case_id", sa.String(length=36), nullable=True),
        sa.Column("run_id", sa.String(length=36), nullable=True),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("surface", sa.String(length=48), nullable=False),
        sa.Column("source_kind", sa.String(length=24), nullable=False),
        sa.Column(
            "outcome",
            sa.String(length=24),
            nullable=False,
            comment="failed|passed|error|timeout|skipped|different_assertion",
        ),
        sa.Column("assertion_id", sa.String(length=64), nullable=False),
        sa.Column("diff_type", sa.String(length=64), nullable=False),
        sa.Column("fingerprint", sa.String(length=128), nullable=False),
        sa.Column("is_independent_repro", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("matched_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("defect_type", sa.String(length=64), nullable=False),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("expected", _MEDIUM_TEXT, nullable=False),
        sa.Column("actual", _MEDIUM_TEXT, nullable=False),
        sa.Column("root_cause", _MEDIUM_TEXT, nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("merged_from_defect_id", sa.String(length=36), nullable=True),
        sa.Column("created_by", sa.JSON(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["defect_id"], ["defects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["test_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["test_case_id"], ["test_cases.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        comment="缺陷观察与复现记录",
        **_MYSQL_OPTS,
    )
    with op.batch_alter_table("defect_observations", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_defect_observations_attempt_id"), ["attempt_id"], unique=True)
        batch_op.create_index(batch_op.f("ix_defect_observations_defect_id"), ["defect_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_defect_observations_fingerprint"), ["fingerprint"], unique=False)
        batch_op.create_index(batch_op.f("ix_defect_observations_test_case_id"), ["test_case_id"], unique=False)

    op.create_table(
        "defect_case_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("defect_id", sa.String(length=36), nullable=False),
        sa.Column("test_case_id", sa.String(length=36), nullable=False),
        sa.Column("relation", sa.String(length=24), nullable=False, comment="primary|linked|split"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["defect_id"], ["defects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["test_case_id"], ["test_cases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("defect_id", "test_case_id", name="uq_defect_case_link"),
        comment="缺陷与用例关联",
        **_MYSQL_OPTS,
    )
    with op.batch_alter_table("defect_case_links", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_defect_case_links_defect_id"), ["defect_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_defect_case_links_test_case_id"), ["test_case_id"], unique=False)

    with op.batch_alter_table("test_scripts", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("expected_hash", sa.String(length=128), nullable=False, server_default="", comment="生成/保存时的用例预期哈希")
        )
        batch_op.add_column(
            sa.Column("script_hash", sa.String(length=128), nullable=False, server_default="", comment="脚本源码 SHA-256")
        )

    with op.batch_alter_table("test_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("manifest_id", sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column("build_id", sa.String(length=128), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("environment", sa.String(length=64), nullable=False, server_default="default"))
        batch_op.create_index(batch_op.f("ix_test_runs_manifest_id"), ["manifest_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_test_runs_manifest_id", "run_manifests", ["manifest_id"], ["id"], ondelete="SET NULL"
        )

    with op.batch_alter_table("test_results", schema=None) as batch_op:
        batch_op.add_column(sa.Column("manifest_item_id", sa.String(length=36), nullable=True))
        batch_op.add_column(
            sa.Column("test_case_version", sa.Integer(), nullable=True, comment="执行时的用例版本号")
        )
        batch_op.add_column(
            sa.Column("locked_hash", sa.String(length=128), nullable=False, server_default="", comment="执行时的预期哈希")
        )
        batch_op.add_column(
            sa.Column("script_hash", sa.String(length=128), nullable=False, server_default="", comment="执行时的脚本 SHA-256")
        )
        batch_op.add_column(
            sa.Column("param_key", sa.String(length=128), nullable=False, server_default="default", comment="参数组合唯一键")
        )
        batch_op.add_column(
            sa.Column(
                "is_valid_for_gate",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
                comment="是否可计入发布门禁（需命中必测断言且非试跑）",
            )
        )
        batch_op.create_index(batch_op.f("ix_test_results_manifest_item_id"), ["manifest_item_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_test_results_manifest_item_id", "run_manifest_items", ["manifest_item_id"], ["id"], ondelete="SET NULL"
        )

    with op.batch_alter_table("release_decisions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("manifest_id", sa.String(length=36), nullable=True))
        batch_op.add_column(
            sa.Column("scope_level", sa.String(length=16), nullable=False, server_default="full", comment="full|partial")
        )
        batch_op.alter_column("quality_score", existing_type=sa.Float(), nullable=True)
        batch_op.create_foreign_key(
            "fk_release_decisions_manifest_id", "run_manifests", ["manifest_id"], ["id"], ondelete="SET NULL"
        )

    with op.batch_alter_table("defects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("fingerprint", sa.String(length=128), nullable=False, server_default="", comment="归一化故障指纹")
        )
        batch_op.add_column(
            sa.Column("build_id", sa.String(length=128), nullable=False, server_default="", comment="发现缺陷的构建标识")
        )
        batch_op.add_column(
            sa.Column("related_defect_ids", sa.JSON(), nullable=True, comment="弱匹配可能相关缺陷 ID 列表")
        )
        batch_op.create_index(batch_op.f("ix_defects_fingerprint"), ["fingerprint"], unique=False)


def downgrade() -> None:
    """回滚 0003 迁移。"""
    with op.batch_alter_table("defects", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_defects_fingerprint"))
        batch_op.drop_column("related_defect_ids")
        batch_op.drop_column("build_id")
        batch_op.drop_column("fingerprint")

    op.execute(sa.text("UPDATE release_decisions SET quality_score = 0.0 WHERE quality_score IS NULL"))
    with op.batch_alter_table("release_decisions", schema=None) as batch_op:
        batch_op.drop_constraint("fk_release_decisions_manifest_id", type_="foreignkey")
        batch_op.alter_column("quality_score", existing_type=sa.Float(), nullable=False)
        batch_op.drop_column("scope_level")
        batch_op.drop_column("manifest_id")

    with op.batch_alter_table("test_results", schema=None) as batch_op:
        batch_op.drop_constraint("fk_test_results_manifest_item_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_test_results_manifest_item_id"))
        batch_op.drop_column("is_valid_for_gate")
        batch_op.drop_column("param_key")
        batch_op.drop_column("script_hash")
        batch_op.drop_column("locked_hash")
        batch_op.drop_column("test_case_version")
        batch_op.drop_column("manifest_item_id")

    with op.batch_alter_table("test_runs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_test_runs_manifest_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_test_runs_manifest_id"))
        batch_op.drop_column("environment")
        batch_op.drop_column("build_id")
        batch_op.drop_column("manifest_id")

    with op.batch_alter_table("test_scripts", schema=None) as batch_op:
        batch_op.drop_column("script_hash")
        batch_op.drop_column("expected_hash")

    with op.batch_alter_table("defect_case_links", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_defect_case_links_test_case_id"))
        batch_op.drop_index(batch_op.f("ix_defect_case_links_defect_id"))
    op.drop_table("defect_case_links")

    with op.batch_alter_table("defect_observations", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_defect_observations_test_case_id"))
        batch_op.drop_index(batch_op.f("ix_defect_observations_fingerprint"))
        batch_op.drop_index(batch_op.f("ix_defect_observations_defect_id"))
        batch_op.drop_index(batch_op.f("ix_defect_observations_attempt_id"))
    op.drop_table("defect_observations")

    with op.batch_alter_table("run_manifest_items", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_run_manifest_items_test_case_id"))
        batch_op.drop_index(batch_op.f("ix_run_manifest_items_manifest_id"))
    op.drop_table("run_manifest_items")

    with op.batch_alter_table("run_manifests", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_run_manifests_version_id"))
        batch_op.drop_index(batch_op.f("ix_run_manifests_project_id"))
    op.drop_table("run_manifests")
