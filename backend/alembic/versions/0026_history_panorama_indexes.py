"""加速按工作空间、动作与资源回溯历史。"""

from alembic import op

revision = "0026_history_panorama_indexes"
down_revision = "0024_qa_fastembed_hnsw_and_ai_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_sys_audit_workspace_action_resource",
        "sys_audit_log", ["workspace_id", "action", "resource_id", "id"],
    )
    op.create_index(
        "ix_ingestion_gap_supplement_history",
        "ingestion_gap_supplement", ["workspace_id", "gap_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_ingestion_gap_supplement_history", table_name="ingestion_gap_supplement")
    op.drop_index("ix_sys_audit_workspace_action_resource", table_name="sys_audit_log")
