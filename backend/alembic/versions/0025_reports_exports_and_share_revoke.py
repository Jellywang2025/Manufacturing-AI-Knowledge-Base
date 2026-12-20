"""保留报告撤回状态和企业 MCP 调用审计回执。"""

import sqlalchemy as sa

from alembic import op

revision = "0025_reports_exports_and_share_revoke"
down_revision = "0024_qa_fastembed_hnsw_and_ai_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analytics_report", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("analytics_report_grant", sa.Column("revoked_at", sa.DateTime(timezone=True)))
    op.create_table(
        "analytics_report_revoked_recipient",
        sa.Column("report_id", sa.Integer(), sa.ForeignKey("analytics_report.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), primary_key=True),
    )
    op.create_table(
        "mcp_enterprise_call_receipt",
        sa.Column("call_id", sa.String(32), primary_key=True),
        sa.Column(
            "audit_id", sa.Integer(), sa.ForeignKey("sys_audit_log.id", ondelete="CASCADE"),
            nullable=False, unique=True,
        ),
    )


def downgrade() -> None:
    op.drop_table("mcp_enterprise_call_receipt")
    # 降级不能重新公开已撤回、删除的报告和授权。
    report = sa.table("analytics_report", sa.column("id"), sa.column("deleted_at"))
    grant = sa.table("analytics_report_grant", sa.column("report_id"), sa.column("revoked_at"))
    deleted = sa.select(report.c.id).where(report.c.deleted_at.is_not(None))
    op.execute(
        grant.delete().where(
            sa.or_(grant.c.revoked_at.is_not(None), grant.c.report_id.in_(deleted))
        )
    )
    op.drop_table("analytics_report_revoked_recipient")
    op.execute(report.delete().where(report.c.deleted_at.is_not(None)))
    op.drop_column("analytics_report_grant", "revoked_at")
    op.drop_column("analytics_report", "deleted_at")
