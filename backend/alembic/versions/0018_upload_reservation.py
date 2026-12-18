"""登记资料暂存状态，支持对象 I/O 期间释放全部数据库锁。"""

import sqlalchemy as sa

from alembic import op

revision = "0018_upload_reservation"
down_revision = "0017_audit_compliance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "kb_pending_upload",
        sa.Column("state", sa.String(16), server_default="reserved", nullable=False),
    )
    op.add_column("kb_pending_upload", sa.Column("expires_at", sa.DateTime(timezone=True)))
    op.add_column("kb_pending_upload", sa.Column("reclaim_token", sa.String(32)))
    op.add_column(
        "kb_pending_upload",
        sa.Column("writer_settled", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    for column in ("writer_settled", "reclaim_token", "expires_at", "state"):
        op.drop_column("kb_pending_upload", column)
