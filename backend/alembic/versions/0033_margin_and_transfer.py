"""订单毛利事实、裁决与单厂迁移记录。"""

import sqlalchemy as sa

from alembic import op

revision = "0033_margin_and_transfer"
down_revision = "0032_external_actions"
branch_labels = None
depends_on = None

_TABLES = (
    "margin_policy", "margin_policy_draft", "margin_revenue_source", "margin_cost", "margin_snapshot", "margin_snapshot_access", "margin_history", "margin_history_access",
    "transfer_pack_record", "transfer_connector_template", "transfer_portable_key",
    "transfer_portable_alias", "transfer_local_review",
)


def _workspace(*, primary_key: bool = False) -> sa.Column:
    return sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"),
                     nullable=False, primary_key=primary_key)


def _order(*, primary_key: bool = False) -> sa.Column:
    return sa.Column("order_no", sa.String(120), primary_key=primary_key, nullable=not primary_key)


def _actor(*, nullable: bool = False) -> sa.Column:
    return sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=nullable)


def _components() -> tuple[sa.Column, ...]:
    return (
        sa.Column("region", sa.String(120)),
        sa.Column("cost", sa.BigInteger()),
        sa.Column("expedite", sa.BigInteger(), nullable=False),
        sa.Column("freight", sa.BigInteger(), nullable=False),
        sa.Column("discount", sa.BigInteger(), nullable=False),
        sa.Column("red_aligned", sa.Boolean(), nullable=False),
        sa.Column("evidence", sa.String(), nullable=False),
        sa.Column("source_batch", sa.Integer(), nullable=False),
        sa.Column("source_position", sa.Integer(), nullable=False),
    )


def upgrade() -> None:
    op.create_table(
        "margin_policy", _workspace(primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("basis", sa.String(16), nullable=False),
        sa.Column("include_expedite", sa.Boolean(), nullable=False),
        sa.Column("redline", sa.String(32), nullable=False),
    )
    op.create_table(
        "margin_policy_draft", _workspace(primary_key=True),
        sa.Column("basis", sa.String(16), nullable=False),
        sa.Column("include_expedite", sa.Boolean(), nullable=False),
        sa.Column("redline", sa.String(32), nullable=False),
    )
    op.create_table(
        "margin_revenue_source", _workspace(primary_key=True),
        sa.Column("mapping_id", sa.Integer(), primary_key=True),
        sa.Column("basis", sa.String(16), primary_key=True),
        sa.Column("table_name", sa.String(120), primary_key=True),
        sa.Column("amount_field", sa.String(120), nullable=False),
        sa.Column("red_reference_field", sa.String(120)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(), nullable=False), _actor(),
    )
    op.create_table(
        "margin_cost", _workspace(primary_key=True), _order(primary_key=True), *_components(),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_table", sa.String(120), nullable=False),
        sa.Column("mapping_id", sa.Integer(), nullable=False),
        sa.Column("source_witness", sa.String(64)),
        sa.Column("owner_id", sa.Integer()),
        sa.Column("department_id", sa.Integer()),
        sa.Column("proposal_id", sa.Integer()),
        sa.Column("assignee_id", sa.Integer()),
        sa.Column("red_witness", sa.String(64)),
        sa.Column("evaluated_fact", sa.String(64)),
        sa.Column("follow_up", sa.String(24)),
    )
    op.create_index("ix_margin_cost_region", "margin_cost", ["workspace_id", "region", "order_no"])
    op.create_table(
        "margin_snapshot", _workspace(primary_key=True), _order(primary_key=True),
        sa.Column("period", sa.Date(), primary_key=True), *_components(),
        sa.Column("contract_key", sa.String(120), nullable=False),
        sa.Column("signer_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("witness", sa.String(64), nullable=False),
        sa.Column("evidence_rows", sa.JSON(), nullable=False),
        sa.Column("scope_complete", sa.Boolean(), nullable=False),
        sa.Column("scope_revision", sa.String(64)),
        sa.Column("contract", sa.BigInteger()),
        sa.Column("invoice", sa.BigInteger()),
        sa.Column("received", sa.BigInteger()),
    )
    op.create_index("ix_margin_snapshot_period", "margin_snapshot", ["workspace_id", "period", "region"])
    op.create_table(
        "margin_snapshot_access",
        sa.Column("workspace_id", sa.Integer(), primary_key=True), _order(primary_key=True),
        sa.Column("period", sa.Date(), primary_key=True),
        sa.Column("owner", sa.String(128), primary_key=True),
        sa.Column("department", sa.String(128), primary_key=True),
        sa.ForeignKeyConstraint(
            ("workspace_id", "order_no", "period"),
            ("margin_snapshot.workspace_id", "margin_snapshot.order_no", "margin_snapshot.period"),
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        "margin_history", sa.Column("id", sa.Integer(), primary_key=True), _workspace(), _order(),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("snapshot_period", sa.Date()),
        sa.Column("contract_key", sa.String(120)), sa.Column("scope_revision", sa.String(64)), _actor(nullable=True),
        sa.Column("before", sa.JSON()), sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "margin_history_access",
        sa.Column("history_id", sa.Integer(), sa.ForeignKey("margin_history.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner", sa.String(128), primary_key=True),
        sa.Column("department", sa.String(128), primary_key=True),
    )
    op.create_index("ix_margin_history_page", "margin_history", ["workspace_id", "created_at", "id"])
    op.create_index("ix_margin_history_order", "margin_history",
                    ["workspace_id", "order_no", "created_at", "id"])
    op.create_table(
        "transfer_pack_record", sa.Column("id", sa.Integer(), primary_key=True), _workspace(), _actor(),
        sa.Column("kind", sa.String(12), nullable=False), sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("package", sa.JSON(), nullable=False),
        sa.Column("section_codes", sa.JSON(), nullable=False),
        sa.Column("baseline", sa.String(64)), sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("conflicts", sa.JSON(), nullable=False), sa.Column("diff", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_transfer_pack_history", "transfer_pack_record", ["workspace_id", "created_at", "id"])
    op.create_index("ix_transfer_pack_status", "transfer_pack_record",
                    ["workspace_id", "status", "created_at", "id"])
    op.create_table(
        "transfer_connector_template", _workspace(primary_key=True),
        sa.Column("code", sa.String(120), primary_key=True),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("bound_code", sa.String(120)),
    )
    op.create_table(
        "transfer_portable_key", _workspace(primary_key=True),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("native_id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(80), nullable=False),
        sa.UniqueConstraint("workspace_id", "kind", "code"),
    )

    op.create_table(
        "transfer_portable_alias", _workspace(primary_key=True),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("local_key", sa.String(160), primary_key=True),
        sa.Column("code", sa.String(80), nullable=False),
        sa.UniqueConstraint("workspace_id", "kind", "code"),
    )
    op.create_table(
        "transfer_local_review", _workspace(primary_key=True),
        sa.Column("section", sa.String(16), primary_key=True),
        sa.Column("code", sa.String(80), primary_key=True),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("bound_id", sa.Integer()),
        sa.Column("bound_witness", sa.String(64)),
        sa.Column("binding", sa.JSON()),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.UniqueConstraint("workspace_id", "section", "bound_id"),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.exec_driver_sql(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for name in _TABLES:
        query = sa.select(sa.literal(1)).select_from(sa.table(name)).limit(1)
        if db.scalar(query) is not None:
            raise RuntimeError("数据库中已有毛利或迁厂业务数据，拒绝降级。")
    for name in reversed(_TABLES):
        op.drop_table(name)
