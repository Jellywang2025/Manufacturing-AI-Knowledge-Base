"""加速历史日期分页与工作空间内的审计回溯。"""

from alembic import op

revision = "0026_history_panorama_indexes"
down_revision = "0025_reports_exports_and_share_revoke"
branch_labels = None
depends_on = None


_DATE_INDEXES = (
    ("ix_ingestion_quality_run_history", "ingestion_quality_run", ("workspace_id", "created_at", "id")),
    ("ix_ingestion_batch_history", "ingestion_batch", ("workspace_id", "created_at", "id")),
    ("ix_ontology_ruling_version_history", "ontology_ruling_version", ("card_id", "confirmed_at", "id")),
    ("ix_mcp_fde_draft_history", "mcp_fde_draft", ("workspace_id", "created_at", "id")),
)


def upgrade() -> None:
    op.create_index(
        "ix_sys_audit_workspace_action_resource",
        "sys_audit_log", ["workspace_id", "action", "resource_id", "id"],
    )
    op.create_index(
        "ix_ingestion_gap_supplement_history",
        "ingestion_gap_supplement", ["workspace_id", "gap_id", "created_at", "id"],
    )
    for index, table, columns in _DATE_INDEXES:
        op.create_index(index, table, list(columns))
    op.create_index(
        "ix_ontology_mapping_version_history", "ontology_mapping_version",
        ["workspace_id", "created_at", "id"], postgresql_include=["created_by"],
    )


def downgrade() -> None:
    op.drop_index("ix_ontology_mapping_version_history", table_name="ontology_mapping_version")
    for index, table, _ in reversed(_DATE_INDEXES):
        op.drop_index(index, table_name=table)
    op.drop_index("ix_ingestion_gap_supplement_history", table_name="ingestion_gap_supplement")
    op.drop_index("ix_sys_audit_workspace_action_resource", table_name="sys_audit_log")
