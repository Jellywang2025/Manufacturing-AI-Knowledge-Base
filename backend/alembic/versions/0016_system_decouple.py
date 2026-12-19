"""移除空的旧字典表和系统审计指向治理令牌的反向外键。"""

import sqlalchemy as sa

from alembic import op

revision = "0016_system_decouple"
down_revision = "0015_mcp_fde"
branch_labels = None
depends_on = None

AUDIT_FK = "fk_sys_audit_log_fde_mcp_token_id"


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        # 与删除处于同一事务，防止检查之后又有旧实例写入。
        db.exec_driver_sql("LOCK TABLE sys_dict_data, sys_dict_type IN ACCESS EXCLUSIVE MODE")
    for name in ("sys_dict_data", "sys_dict_type"):
        if db.exec_driver_sql(f"SELECT 1 FROM {name} LIMIT 1").scalar() is not None:
            raise RuntimeError(f"{name} 含历史数据，请先导出并人工处理后再升级")
    op.drop_table("sys_dict_data")
    op.drop_table("sys_dict_type")
    with op.batch_alter_table("sys_audit_log") as batch:
        batch.drop_constraint(AUDIT_FK, type_="foreignkey")


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.exec_driver_sql("""
        SELECT 1
        FROM sys_audit_log AS audit
        LEFT JOIN mcp_fde_token AS token ON token.id = audit.fde_mcp_token_id
        WHERE audit.fde_mcp_token_id IS NOT NULL AND token.id IS NULL
        LIMIT 1
    """).scalar()
        is not None
    ):
        raise RuntimeError("存在指向历史治理令牌的审计记录，无法恢复旧版外键")
    with op.batch_alter_table("sys_audit_log") as batch:
        batch.create_foreign_key(
            AUDIT_FK,
            "mcp_fde_token",
            ["fde_mcp_token_id"],
            ["id"],
        )
    op.create_table(
        "sys_dict_type",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("code", sa.String(80), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.UniqueConstraint("workspace_id", "code"),
    )
    op.create_table(
        "sys_dict_data",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dict_type_id", sa.Integer(), sa.ForeignKey("sys_dict_type.id"), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("value", sa.String(120), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.UniqueConstraint("dict_type_id", "value"),
    )
