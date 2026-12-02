"""创建工作空间只读数据源和落仓批次表。"""

import sqlalchemy as sa

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingestion_datasource",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("source_system", sa.String(120), nullable=False),
        sa.Column("db_type", sa.String(20), nullable=False),
        sa.Column("connection_encrypted", sa.Text(), nullable=False),
        sa.Column("password_encrypted", sa.Text()),
        sa.Column("password_masked", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_ingestion_datasource_workspace_id", "ingestion_datasource", ["workspace_id"]
    )
    op.create_table(
        "ingestion_batch",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("datasource_id", sa.Integer()),
        sa.Column("source_system", sa.String(120), nullable=False),
        sa.Column("target_table", sa.String(128), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("storage_key", sa.String(255)),
        sa.Column("filename", sa.String(255)),
        sa.Column("sheet_name", sa.String(31)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "datasource_id"],
            ["ingestion_datasource.workspace_id", "ingestion_datasource.id"],
        ),
    )
    op.create_index("ix_ingestion_batch_workspace_id", "ingestion_batch", ["workspace_id"])


def downgrade() -> None:
    op.drop_index("ix_ingestion_batch_workspace_id", table_name="ingestion_batch")
    op.drop_table("ingestion_batch")
    op.drop_index("ix_ingestion_datasource_workspace_id", table_name="ingestion_datasource")
    op.drop_table("ingestion_datasource")
