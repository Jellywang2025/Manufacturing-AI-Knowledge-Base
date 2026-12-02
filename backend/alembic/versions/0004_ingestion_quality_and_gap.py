"""创建质量体检、白话核对单与数据缺口台账。"""

import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def workspace() -> sa.Column[int]:
    return sa.Column(
        "workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "ingestion_quality_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        workspace(),
        sa.Column("overall_score", sa.Float(), nullable=False),
        sa.Column("alignment_rate", sa.Float(), nullable=False),
        sa.Column("dimensions", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "id"),
    )
    op.create_table(
        "ingestion_quality_issue",
        sa.Column("id", sa.Integer(), primary_key=True),
        workspace(),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("dimension", sa.String(20), nullable=False),
        sa.Column("table_name", sa.String(128), nullable=False),
        sa.Column("raw_doc_no", sa.Text(), nullable=False),
        sa.Column("field_name", sa.String(128), nullable=False),
        sa.Column("issue_type", sa.String(40), nullable=False),
        sa.Column("plain_summary", sa.Text(), nullable=False),
        sa.UniqueConstraint("workspace_id", "run_id", "id"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["ingestion_quality_run.workspace_id", "ingestion_quality_run.id"],
        ),
    )
    op.create_table(
        "ingestion_reconciliation_item",
        sa.Column("id", sa.Integer(), primary_key=True),
        workspace(),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("issue_id", sa.Integer(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("selected_option", sa.Text()),
        sa.Column("business_note", sa.Text()),
        sa.Column("confirmed_by", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_id", "issue_id"],
            [
                "ingestion_quality_issue.workspace_id",
                "ingestion_quality_issue.run_id",
                "ingestion_quality_issue.id",
            ],
        ),
    )
    op.create_table(
        "ingestion_data_gap",
        sa.Column("id", sa.Integer(), primary_key=True),
        workspace(),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("gap_type", sa.String(40), nullable=False),
        sa.Column("affected_scope", sa.Text(), nullable=False),
        sa.Column("degradation_strategy", sa.Text(), nullable=False),
        sa.Column("owner_name", sa.String(120), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workspace_id", "id"),
    )
    op.create_table(
        "ingestion_gap_supplement",
        sa.Column("id", sa.Integer(), primary_key=True),
        workspace(),
        sa.Column("gap_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(255)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "gap_id"],
            ["ingestion_data_gap.workspace_id", "ingestion_data_gap.id"],
        ),
    )
    for table, column in (
        ("ingestion_quality_run", "workspace_id"),
        ("ingestion_quality_issue", "run_id"),
        ("ingestion_reconciliation_item", "run_id"),
        ("ingestion_data_gap", "workspace_id"),
        ("ingestion_gap_supplement", "workspace_id"),
    ):
        op.create_index(f"ix_{table}_{column}", table, [column])


def downgrade() -> None:
    op.drop_table("ingestion_gap_supplement")
    op.drop_table("ingestion_data_gap")
    op.drop_table("ingestion_reconciliation_item")
    op.drop_table("ingestion_quality_issue")
    op.drop_table("ingestion_quality_run")
