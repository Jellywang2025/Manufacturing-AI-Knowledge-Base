"""保存企业 MCP 发布开关及管理员确认的缺口。"""

import sqlalchemy as sa

from alembic import op

revision = "0013_mcp_enterprise"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_enterprise_publication",
        sa.Column(
            "workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), primary_key=True
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("confirmed_warnings", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("mcp_enterprise_publication")
