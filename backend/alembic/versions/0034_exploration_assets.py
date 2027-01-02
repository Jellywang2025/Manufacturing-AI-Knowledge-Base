"""经营查证资产、版本历史和跨渠道 STOP 来源。"""

import sqlalchemy as sa

from alembic import op

revision = "0034_exploration_assets"
down_revision = "0033_margin_and_transfer"
branch_labels = None
depends_on = None

TABLES = (
    "exploration_source", "exploration_document_purpose", "exploration_monitor_observation",
    "exploration_asset_event", "exploration_asset", "exploration_stop",
)


def upgrade() -> None:
    op.create_table(
        "exploration_stop",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("mapping_id", sa.Integer, sa.ForeignKey("ontology_mapping_version.id"), nullable=False),
        sa.Column("batch_id", sa.Integer, sa.ForeignKey("ingestion_batch.id"), nullable=False),
        sa.Column("source_position", sa.BigInteger, nullable=False),
        sa.Column("source_proof", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.Integer),
        sa.Column("dept_id", sa.Integer),
        sa.Column("order_no", sa.String(120), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("fact_version", sa.String(64), nullable=False),
        sa.Column("request_key", sa.String(200), nullable=False),
        sa.Column("proposal_id", sa.Integer),
        sa.Column("proposal_version", sa.Integer),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workspace_id", "order_no", "action", "fact_version"),
        sa.UniqueConstraint("workspace_id", "actor_id", "request_key"),
    )
    op.create_table(
        "exploration_asset",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("guide_id", sa.Integer, sa.ForeignKey("rule_asset.id")),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("path", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_status", sa.String(16)),
        sa.Column("originating_session_id", sa.String(64)),
        sa.Column("save_key", sa.String(64), unique=True),
    )
    op.create_index("ix_exploration_asset_page", "exploration_asset", ["workspace_id", "actor_id", "updated_at", "id"])
    op.create_index("ix_exploration_asset_status", "exploration_asset",
                    ["workspace_id", "actor_id", "status", "updated_at", "id"])
    op.create_index("ix_exploration_monitor_due", "exploration_asset", ["kind", "status", "next_run_at", "id"])
    op.create_index("ix_exploration_monitor_origin", "exploration_asset", ["originating_session_id"])
    op.create_table(
        "exploration_document_purpose",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("document_id", sa.Integer, sa.ForeignKey("kb_document.id"), nullable=False, unique=True),
        sa.Column("workspace_id", sa.Integer, sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("purpose", sa.String(12), nullable=False),
        sa.Column("document_version", sa.String(120), nullable=False),
        sa.Column("recognition_id", sa.Integer, nullable=False),
        sa.Column("fact_revision", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "exploration_source",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("asset_id", sa.Integer, sa.ForeignKey("exploration_asset.id"), nullable=False),
        sa.Column("document_id", sa.Integer, sa.ForeignKey("kb_document.id"), nullable=False),
        sa.Column("purpose_id", sa.Integer, sa.ForeignKey("exploration_document_purpose.id"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("document_version", sa.String(120), nullable=False),
        sa.Column("recognition_id", sa.Integer, nullable=False),
        sa.Column("fact_revision", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("asset_id", "document_id"),
    )
    op.create_table("exploration_monitor_revocation", sa.Column("identifier", sa.String(64), primary_key=True))
    op.create_table(
        "exploration_asset_event",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("asset_id", sa.Integer, sa.ForeignKey("exploration_asset.id"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("before", sa.JSON),
        sa.Column("after", sa.JSON, nullable=False),
        sa.UniqueConstraint("asset_id", "version"),
    )
    op.create_index("ix_exploration_event_asset", "exploration_asset_event", ["asset_id", "at", "id"])
    op.create_table(
        "exploration_monitor_observation",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("asset_id", sa.Integer, sa.ForeignKey("exploration_asset.id"), nullable=False),
        sa.Column("epoch", sa.Integer, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.JSON, nullable=False),
    )
    op.create_index("ix_exploration_observation_asset", "exploration_monitor_observation", ["asset_id", "at", "id"])


def downgrade() -> None:
    connection = op.get_bind()
    for name in TABLES:
        table = sa.table(name, sa.column("id", sa.Integer))
        if connection.scalar(sa.select(table.c.id).limit(1)) is not None:
            raise RuntimeError("经营查证资产或提案已有业务记录，禁止降级")
    revocations = sa.table("exploration_monitor_revocation", sa.column("identifier", sa.String(64)))
    if connection.scalar(sa.select(revocations.c.identifier).limit(1)) is not None:
        raise RuntimeError("已有监控委托撤销记录，禁止降级")
    op.drop_table("exploration_monitor_revocation")
    for name in TABLES:
        op.drop_table(name)
