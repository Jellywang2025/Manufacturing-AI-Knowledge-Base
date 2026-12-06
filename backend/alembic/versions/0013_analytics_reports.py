"""持久保存分析记录、私有快照及其显式分享授权。"""

import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analytics_analysis_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("scene", sa.String(20), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("data_scope", sa.JSON(), nullable=False),
    )
    op.create_table(
        "analytics_report",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column(
            "run_id", sa.Integer(), sa.ForeignKey("analytics_analysis_run.id"), nullable=False
        ),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_analytics_report_workspace_owner", "analytics_report", ["workspace_id", "user_id"]
    )
    op.create_table(
        "analytics_report_grant",
        sa.Column(
            "report_id", sa.Integer(), sa.ForeignKey("analytics_report.id"), primary_key=True
        ),
        sa.Column("target_type", sa.String(10), primary_key=True),
        sa.Column("target_id", sa.Integer(), primary_key=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acknowledged", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    tables = ("analytics_report_grant", "analytics_report", "analytics_analysis_run")
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        bind.exec_driver_sql("UPDATE analytics_report SET id = id WHERE 0")
    if any(bind.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) for name in tables):
        raise RuntimeError("分析报告库已有留档，降级前须保留业务数据。")
    for name in tables:
        op.drop_table(name)
