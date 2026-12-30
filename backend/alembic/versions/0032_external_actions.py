"""受控外部动作、目标配置与 M6 回执。"""

import sqlalchemy as sa

from alembic import op

revision = "0032_external_actions"
down_revision = "0031_im_identity_and_replay"
branch_labels = None
depends_on = None


def upgrade() -> None:

    op.create_table(
        "external_control",
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("halted", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("workspace_id"),
    )
    op.create_table(
        "external_control_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("external_control.workspace_id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=True),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "version", name="uq_external_control_history_version"),
    )
    op.create_table(
        "external_connector",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("credentials", sa.Text(), nullable=False),
        sa.Column("credential_scope", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("datasource_id", sa.Integer(), nullable=True),
        sa.Column("datasource_version", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["datasource_id"],
            ["ingestion_datasource.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "code", name="uq_external_connector_code"),
    )
    op.create_table(
        "external_connector_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("connector_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["external_connector.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "connector_id", "version", name="uq_external_connector_history_version"
        ),
    )
    op.create_table(
        "external_grant",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("connector_id", sa.Integer(), nullable=False),
        sa.Column("connector_version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("object_type", sa.String(length=24), nullable=False),
        sa.Column("max_amount", sa.Numeric(precision=28, scale=6), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("authority", sa.Text(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["external_connector.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "external_run",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("order_no", sa.String(length=120), nullable=False),
        sa.Column("contract_no", sa.String(length=120), nullable=False),
        sa.Column("source_batch", sa.Integer(), nullable=False),
        sa.Column("source_position", sa.Integer(), nullable=False),
        sa.Column("source_department", sa.Integer(), nullable=True),
        sa.Column("source_owner", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Numeric(precision=28, scale=6), nullable=False),
        sa.Column("source_version", sa.String(length=64), nullable=False),
        sa.Column("source_mapping_id", sa.Integer(), nullable=True),
        sa.Column("source_witness", sa.String(length=64), nullable=True),
        sa.Column("idempotency_key", sa.String(length=120), nullable=False),
        sa.Column("intent", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("control_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stop_reason", sa.String(length=160), nullable=True),
        sa.Column("operator_id", sa.Integer(), nullable=False),
        sa.Column("authority", sa.Text(), nullable=False),
        sa.Column("approval", sa.Text(), nullable=True),
        sa.Column("m6_review_required", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("proposal_id", sa.Integer(), nullable=True),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["operator_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "idempotency_key", name="uq_external_run_request"),
        sa.UniqueConstraint("workspace_id", "intent", name="uq_external_run_intent"),
    )
    op.create_table(
        "external_step",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("connector_id", sa.Integer(), nullable=False),
        sa.Column("connector_version", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("business_key", sa.String(length=64), nullable=True),
        sa.Column("external_no", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.String(length=160), nullable=True),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("owner_name", sa.String(length=120), nullable=True),
        sa.Column("receipt_no", sa.String(length=160), nullable=True),
        sa.Column("target_snapshot", sa.Text(), nullable=True),
        sa.Column("datasource_id", sa.Integer(), nullable=True),
        sa.Column("datasource_version", sa.Integer(), nullable=True),
        sa.Column("fingerprint", sa.String(length=160), nullable=True),
        sa.Column("modified_at", sa.BigInteger(), nullable=True),
        sa.Column("fields", sa.JSON(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("dispatch_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("absence_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("absence_target_snapshot", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["external_connector.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["external_run.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("external_no", name="uq_external_step_outbound"),
        sa.UniqueConstraint("run_id", "position", name="uq_external_step_position"),
        sa.UniqueConstraint("workspace_id", "business_key", name="uq_external_step_business"),
    )
    op.create_table(
        "external_run_event",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("step_id", sa.Integer(), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["external_run.id"],
        ),
        sa.ForeignKeyConstraint(
            ["step_id"],
            ["external_step.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "version", name="uq_external_run_event_version"),
    )
    op.create_index(
        "ix_external_connector_binding",
        "external_connector",
        ["workspace_id", "datasource_id", "datasource_version"],
        unique=False,
    )
    op.create_index(
        "ix_external_grant_lookup",
        "external_grant",
        ["workspace_id", "connector_id", "connector_version", "action"],
        unique=False,
    )
    op.create_index(
        "ix_external_run_order", "external_run", ["workspace_id", "order_no"], unique=False
    )
    op.create_index(
        "ix_external_run_page", "external_run", ["workspace_id", "created_at", "id"], unique=False
    )
    op.create_index(
        "ix_external_run_status_page",
        "external_run",
        ["workspace_id", "status", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_external_step_echo",
        "external_step",
        ["workspace_id", "datasource_id", "datasource_version", "receipt_no"],
        unique=False,
    )


def downgrade() -> None:
    tables = (
        "external_run_event",
        "external_step",
        "external_run",
        "external_grant",
        "external_connector_history",
        "external_connector",
        "external_control_history",
        "external_control",
    )
    connection = op.get_bind()
    for name in tables:
        table = sa.table(name)
        if connection.scalar(sa.select(sa.literal(1)).select_from(table).limit(1)) is not None:
            raise RuntimeError("外部动作存在配置或业务历史，禁止破坏性降级")
    for name in tables:
        op.drop_table(name)
