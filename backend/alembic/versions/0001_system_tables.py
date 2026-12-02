"""初始化系统表"""

import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "sys_permission",
        sa.Column("code", sa.String(length=120), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.PrimaryKeyConstraint("code"),
    )
    op.create_table(
        "sys_workspace",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
    )
    op.create_table(
        "sys_config",
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("encrypted_value", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("workspace_id", "key"),
    )
    op.create_table(
        "sys_dept",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("ancestors", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["sys_dept.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_sys_dept_workspace_id"), "sys_dept", ["workspace_id"], unique=False)
    op.create_table(
        "sys_dict_type",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "code"),
    )
    op.create_table(
        "sys_role",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("data_scope", sa.String(length=24), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "code"),
    )
    op.create_table(
        "sys_dict_data",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("dict_type_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("value", sa.String(length=120), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dict_type_id"],
            ["sys_dict_type.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dict_type_id", "value"),
    )
    op.create_table(
        "sys_role_dept",
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("dept_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dept_id"],
            ["sys_dept.id"],
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["sys_role.id"],
        ),
        sa.PrimaryKeyConstraint("role_id", "dept_id"),
    )
    op.create_table(
        "sys_role_permission",
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("permission_code", sa.String(length=120), nullable=False),
        sa.ForeignKeyConstraint(
            ["permission_code"],
            ["sys_permission.code"],
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["sys_role.id"],
        ),
        sa.PrimaryKeyConstraint("role_id", "permission_code"),
    )
    op.create_table(
        "sys_user",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=True),
        sa.Column("dept_id", sa.Integer(), nullable=True),
        sa.Column("username", sa.String(length=80), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("is_fde_admin", sa.Boolean(), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), nullable=False),
        sa.Column("auth_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dept_id"],
            ["sys_dept.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("username"),
    )
    op.create_index(op.f("ix_sys_user_workspace_id"), "sys_user", ["workspace_id"], unique=False)
    op.create_table(
        "sys_mcp_token",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("bound_user_id", sa.Integer(), nullable=True),
        sa.Column("bound_role_id", sa.Integer(), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("token_mask", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["bound_role_id"],
            ["sys_role.id"],
        ),
        sa.ForeignKeyConstraint(
            ["bound_user_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        op.f("ix_sys_mcp_token_workspace_id"), "sys_mcp_token", ["workspace_id"], unique=False
    )
    op.create_table(
        "sys_user_role",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["sys_role.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["sys_user.id"],
        ),
        sa.PrimaryKeyConstraint("user_id", "role_id"),
    )
    op.create_table(
        "sys_audit_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("mcp_token_id", sa.Integer(), nullable=True),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("resource_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["mcp_token_id"],
            ["sys_mcp_token.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_sys_audit_log_workspace_id"), "sys_audit_log", ["workspace_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_sys_audit_log_workspace_id"), table_name="sys_audit_log")
    op.drop_table("sys_audit_log")
    op.drop_table("sys_user_role")
    op.drop_index(op.f("ix_sys_mcp_token_workspace_id"), table_name="sys_mcp_token")
    op.drop_table("sys_mcp_token")
    op.drop_index(op.f("ix_sys_user_workspace_id"), table_name="sys_user")
    op.drop_table("sys_user")
    op.drop_table("sys_role_permission")
    op.drop_table("sys_role_dept")
    op.drop_table("sys_dict_data")
    op.drop_table("sys_role")
    op.drop_table("sys_dict_type")
    op.drop_index(op.f("ix_sys_dept_workspace_id"), table_name="sys_dept")
    op.drop_table("sys_dept")
    op.drop_table("sys_config")
    op.drop_table("sys_workspace")
    op.drop_table("sys_permission")
