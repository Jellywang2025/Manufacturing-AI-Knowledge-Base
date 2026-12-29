"""统一拍板提案、处置历史和事务发件箱。"""

import sqlalchemy as sa

from alembic import op

revision = "0030_harness_outbox"
down_revision = "0029_knowledge_rule_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("otc_commitment", sa.Column("priority", sa.Boolean(), nullable=True))
    op.create_index("ix_otc_commitment_harness_scan", "otc_commitment", ["workspace_id", "id"])
    op.create_table(
        "harness_publication",
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("cash_epoch", sa.Integer(), nullable=False),
        sa.Column("delivery_epoch", sa.Integer(), nullable=False),
    )
    op.create_table(
        "harness_proposal",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("risk", sa.String(16), nullable=False),
        sa.Column("object_id", sa.String(705), nullable=False),
        sa.Column("source_label", sa.String(), nullable=False),
        sa.Column("assignee_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("escalation_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("escalated_to_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("prior_proposal_id", sa.Integer(), sa.ForeignKey("harness_proposal.id")),
        sa.Column("source_epoch", sa.Integer(), nullable=False),
        sa.Column("source_scope", sa.String(64), nullable=False),
        sa.Column("source_needs_claim", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("fact_version", sa.String(64), nullable=False),
        sa.Column("rule", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("level", sa.String(8), nullable=False),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column("impact", sa.JSON(), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("remind_at", sa.DateTime(timezone=True)),
        sa.Column("reminder_cycle", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_harness_proposal_inbox", "harness_proposal",
        ["workspace_id", "assignee_id", "status", "updated_at", "id"],
    )
    op.create_index(
        "ix_harness_proposal_source", "harness_proposal", ["workspace_id", "risk", "object_id", "id"],
    )
    op.create_index(
        "ix_harness_proposal_escalated", "harness_proposal", ["workspace_id", "escalated_to_id", "status", "id"],
    )
    op.create_table(
        "harness_followup",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("proposal_id", sa.Integer(), sa.ForeignKey("harness_proposal.id"), nullable=False),
        sa.Column("recipient_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=True),
        sa.Column("event_id", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workspace_id", "event_id"),
    )
    op.create_index("ix_harness_followup_recipient", "harness_followup", ["workspace_id", "recipient_id", "id"])
    op.create_table(
        "harness_decision",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("proposal_id", sa.Integer(), sa.ForeignKey("harness_proposal.id"), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("before", sa.JSON()),
        sa.Column("after", sa.JSON(), nullable=False),
    )
    op.create_index("ix_harness_decision_history", "harness_decision", ["proposal_id", "at", "id"])
    op.create_table(
        "harness_outbox",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("proposal_id", sa.Integer()),
        sa.Column("event_id", sa.String(120), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("task_id", sa.Integer()),
        sa.UniqueConstraint("workspace_id", "event_id"),
    )
    op.create_index("ix_harness_outbox_pending", "harness_outbox", ["completed_at", "available_at", "id"])


def downgrade() -> None:
    connection = op.get_bind()
    affected = ("harness_outbox", "harness_followup", "harness_decision", "harness_proposal", "harness_publication")
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql(
            f"LOCK TABLE {', '.join((*affected, 'otc_commitment'))} IN ACCESS EXCLUSIVE MODE"
        )
    for name in affected:
        if connection.scalar(sa.select(sa.literal(1)).select_from(sa.table(name)).limit(1)) is not None:
            raise RuntimeError("检测到 Harness 业务数据，拒绝降级")
    if connection.execute(sa.text("SELECT 1 FROM otc_commitment WHERE priority IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("检测到交付承诺重点标记，拒绝降级")
    for name in affected:
        op.drop_table(name)
    op.drop_index("ix_otc_commitment_harness_scan", table_name="otc_commitment")
    op.drop_column("otc_commitment", "priority")
