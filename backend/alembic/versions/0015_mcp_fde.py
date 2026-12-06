"""创建与企业消费凭据分离的治理令牌和网页草案。"""

import sqlalchemy as sa

from alembic import op

revision = "0015_mcp_fde"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_fde_token",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("auth_version", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("token_mask", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_mcp_fde_token_workspace_id", "mcp_fde_token", ["workspace_id"])
    op.create_table(
        "mcp_fde_draft",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("token_id", sa.Integer(), sa.ForeignKey("mcp_fde_token.id"), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=True),
    )
    op.create_index(
        "ix_mcp_fde_draft_workspace_status", "mcp_fde_draft", ["workspace_id", "status"]
    )
    with op.batch_alter_table("sys_audit_log") as batch:
        batch.add_column(sa.Column("fde_mcp_token_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_sys_audit_log_fde_mcp_token_id",
            "mcp_fde_token",
            ["fde_mcp_token_id"],
            ["id"],
        )
    op.add_column("ingestion_batch", sa.Column("fde_request_key", sa.String(64), nullable=True))
    op.create_index(
        "ix_ingestion_batch_fde_request",
        "ingestion_batch",
        ["workspace_id", "fde_request_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_ingestion_batch_fde_request", table_name="ingestion_batch")
    op.drop_column("ingestion_batch", "fde_request_key")
    with op.batch_alter_table("sys_audit_log") as batch:
        batch.drop_constraint("fk_sys_audit_log_fde_mcp_token_id", type_="foreignkey")
        batch.drop_column("fde_mcp_token_id")
    op.drop_table("mcp_fde_draft")
    op.drop_table("mcp_fde_token")
