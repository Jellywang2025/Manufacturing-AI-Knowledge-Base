"""企业经营预警设置、首页偏好与结算依据版本。"""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analytics_overview_preference",
        sa.Column(
            "workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), primary_key=True
        ),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), primary_key=True),
        sa.Column("priority", sa.String(24), nullable=False),
    )
    op.create_table(
        "analytics_overview_settings",
        sa.Column(
            "workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), primary_key=True
        ),
        sa.Column("warning_days", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "analytics_settlement_revision",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("record_key", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date()),
        sa.Column("trigger_date", sa.Date()),
        sa.Column("payment_node", sa.String(240)),
        sa.Column("confirmed_amount_text", sa.String(80)),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("attachment_ids", sa.JSON(), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("username", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "record_key", "version"),
    )
    op.create_table(
        "analytics_settlement_attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("record_key", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(240), nullable=False),
        sa.Column("object_key", sa.String(120), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    protected = (
        "analytics_settlement_attachment",
        "analytics_settlement_revision",
        "analytics_overview_preference",
        "analytics_overview_settings",
    )
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql(f"LOCK TABLE {', '.join(protected)} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        bind.exec_driver_sql("UPDATE analytics_settlement_revision SET id = id WHERE 0")
    if any(bind.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) for name in protected):
        raise RuntimeError("经营预警中已有设置或补录记录，降级前须保留业务数据。")
    for name in protected:
        op.drop_table(name)
