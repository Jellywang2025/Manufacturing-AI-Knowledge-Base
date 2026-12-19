"""保留分析报告删除与授权撤回状态。"""

import sqlalchemy as sa

from alembic import op

revision = "0025_reports_exports_and_share_revoke"
down_revision = "0024_qa_fastembed_hnsw_and_ai_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analytics_report", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("analytics_report_grant", sa.Column("revoked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    # 降级不能重新公开已撤回、删除的报告和授权。
    report = sa.table("analytics_report", sa.column("id"), sa.column("deleted_at"))
    grant = sa.table("analytics_report_grant", sa.column("report_id"), sa.column("revoked_at"))
    deleted = sa.select(report.c.id).where(report.c.deleted_at.is_not(None))
    op.execute(
        grant.delete().where(
            sa.or_(grant.c.revoked_at.is_not(None), grant.c.report_id.in_(deleted))
        )
    )
    op.execute(report.delete().where(report.c.deleted_at.is_not(None)))
    op.drop_column("analytics_report_grant", "revoked_at")
    op.drop_column("analytics_report", "deleted_at")
