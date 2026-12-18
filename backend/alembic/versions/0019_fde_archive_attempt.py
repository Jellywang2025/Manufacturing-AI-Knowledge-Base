"""持久登记治理落仓的独有原件尝试。"""

import sqlalchemy as sa

from alembic import op

revision = "0019_fde_archive_attempt"
down_revision = "0018_upload_reservation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingestion_fde_archive_attempt",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("batch_id", sa.Integer(), sa.ForeignKey("ingestion_batch.id"), nullable=False),
        sa.Column("fde_request_key", sa.String(64), nullable=False),
        sa.Column("relative_key", sa.String(255), nullable=False),
        sa.Column("retry_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reclaim_token", sa.String(32)),
        sa.Column("writer_settled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_index(
        "ix_ingestion_fde_archive_retry",
        "ingestion_fde_archive_attempt",
        ["workspace_id", "batch_id", "retry_after"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE ingestion_fde_archive_attempt IN ACCESS EXCLUSIVE MODE"))
    elif connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE ingestion_fde_archive_attempt SET id = id WHERE 1 = 0"))
    pending = connection.execute(
        sa.text("SELECT 1 FROM ingestion_fde_archive_attempt LIMIT 1")
    ).first()
    if pending is not None:
        raise RuntimeError("存在未核实的归档尝试，请先核对或清理后再回退")
    op.drop_table("ingestion_fde_archive_attempt")
