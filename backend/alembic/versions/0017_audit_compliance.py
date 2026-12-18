"""为存量和新审计事件增加合规台账字段。"""

import sqlalchemy as sa

from alembic import op

revision = "0017_audit_compliance"
down_revision = "0016_system_decouple"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sys_audit_log", sa.Column("ip", sa.String(45)))
    op.add_column("sys_audit_log", sa.Column("request_id", sa.String(32)))
    op.add_column("sys_audit_log", sa.Column("actor_name", sa.String(120)))
    op.add_column("sys_audit_log", sa.Column("diff", sa.JSON(none_as_null=True)))
    op.create_index(
        "ix_sys_audit_workspace_time", "sys_audit_log", ["workspace_id", "created_at", "id"]
    )
    op.create_index(
        "ix_sys_audit_workspace_actor_time",
        "sys_audit_log",
        ["workspace_id", "user_id", "created_at", "id"],
    )
    op.create_index(
        "ix_sys_audit_workspace_action_time",
        "sys_audit_log",
        ["workspace_id", "action", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_sys_audit_workspace_action_time", table_name="sys_audit_log")
    op.drop_index("ix_sys_audit_workspace_actor_time", table_name="sys_audit_log")
    op.drop_index("ix_sys_audit_workspace_time", table_name="sys_audit_log")
    for column in ("diff", "actor_name", "request_id", "ip"):
        op.drop_column("sys_audit_log", column)
