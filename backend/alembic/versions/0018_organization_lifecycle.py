"""存量组织记录保持有效，增加启停与逻辑删除状态。"""

import sqlalchemy as sa

from alembic import op

revision = "0018_org_lifecycle"
down_revision = "0017_audit_compliance"
branch_labels = None
depends_on = None

ORG_TABLES = ("sys_user", "sys_dept", "sys_role")


def upgrade() -> None:
    op.add_column("sys_user", sa.Column("display_name", sa.String(120)))
    for table in ORG_TABLES:
        op.add_column(
            table, sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        op.add_column(table, sa.Column("disabled_at", sa.DateTime(timezone=True)))
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True)))
    for column in ("bound_user_id", "bound_role_id"):
        op.create_index(f"ix_sys_mcp_token_{column}", "sys_mcp_token", [column])


def downgrade() -> None:
    for column in ("bound_user_id", "bound_role_id"):
        op.drop_index(f"ix_sys_mcp_token_{column}", table_name="sys_mcp_token")
    for table in reversed(ORG_TABLES):
        for column in ("deleted_at", "disabled_at", "is_active"):
            op.drop_column(table, column)
    op.drop_column("sys_user", "display_name")
