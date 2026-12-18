"""每个项目独立维护按工作流生效的 Markdown 技能。"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    # 旧项目保留 NULL，加载时等效于没有定制技能。
    op.add_column("projects", sa.Column("agent_skills", sa.JSON(), nullable=True, comment="项目专属技能及生效环节"))


def downgrade() -> None:
    op.drop_column("projects", "agent_skills")
