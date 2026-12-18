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
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE kb_pending_upload IN ACCESS EXCLUSIVE MODE"))
    elif connection.dialect.name == "sqlite":
        # 空更新先开启写事务，检查到删列之间不允许并行登记。
        connection.execute(sa.text("UPDATE kb_pending_upload SET created_at = created_at WHERE 1 = 0"))
    pending = connection.execute(sa.text("""
        SELECT 1 FROM kb_pending_upload
        WHERE writer_settled = FALSE OR state <> 'reserved'
           OR expires_at IS NOT NULL OR reclaim_token IS NOT NULL
        LIMIT 1
    """)).first()
    if pending is not None:
        raise RuntimeError("尚有未安全结束的资料上传，无法回退")
    for column in ("writer_settled", "reclaim_token", "expires_at", "state"):
        op.drop_column("kb_pending_upload", column)
