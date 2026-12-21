"""启用多源游标、批次重跑、缺口绑定和体检证据批次。"""

import sqlalchemy as sa

from alembic import op

revision = "0022_connectors_dlt_and_gap_target"
down_revision = "0021_worker_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.alter_column("alembic_version", "version_num", type_=sa.String(64))
    op.add_column("ingestion_datasource", sa.Column("connector_config", sa.JSON))
    op.add_column("ingestion_datasource", sa.Column("sync_cursor", sa.JSON))
    op.add_column(
        "ingestion_datasource", sa.Column("version", sa.Integer, nullable=False, server_default="1")
    )
    op.add_column("ingestion_datasource", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("ingestion_batch", sa.Column("sync_encrypted", sa.Text))
    op.add_column("ingestion_batch", sa.Column("retry_of_batch_id", sa.Integer))
    op.add_column("ingestion_data_gap", sa.Column("target_table", sa.String(128)))
    op.add_column("ingestion_data_gap", sa.Column("target_field", sa.String(128)))
    op.add_column("ingestion_quality_run", sa.Column("raw_batches", sa.JSON))
    op.add_column("ingestion_quality_run", sa.Column("allocation_batches", sa.JSON))
    op.add_column("ingestion_quality_run", sa.Column("custom_batch_snapshot", sa.JSON))
    op.add_column("ingestion_quality_run", sa.Column("gap_snapshot", sa.JSON))


def downgrade() -> None:
    # 保留旧头写回需要的长度，避免截断当前迁移号。
    for table, field in (
        ("ingestion_quality_run", "gap_snapshot"),
        ("ingestion_quality_run", "custom_batch_snapshot"),
        ("ingestion_quality_run", "allocation_batches"),
        ("ingestion_quality_run", "raw_batches"),
        ("ingestion_data_gap", "target_field"),
        ("ingestion_data_gap", "target_table"),
        ("ingestion_batch", "retry_of_batch_id"),
        ("ingestion_batch", "sync_encrypted"),
        ("ingestion_datasource", "deleted_at"),
        ("ingestion_datasource", "version"),
        ("ingestion_datasource", "sync_cursor"),
        ("ingestion_datasource", "connector_config"),
    ):
        op.drop_column(table, field)
