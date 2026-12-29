"""对外交付承诺、分段进度与银行流水拆单认领。"""

import sqlalchemy as sa

from alembic import op

revision = "0028_otc_commitments_and_claims"
down_revision = "0027_ontology_metrics_and_objects"
branch_labels = None
depends_on = None

_TABLES = (
    "otc_commitment", "otc_commitment_contact", "otc_commitment_segment", "otc_commitment_reschedule",
    "otc_commitment_event", "otc_bank_receipt", "otc_bank_claim", "otc_bank_allocation", "otc_receipt_event",
)


def link(name: str, target: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey(f"{target}.id"), nullable=nullable)


def identity() -> sa.Column:
    return sa.Column("id", sa.Integer(), primary_key=True)


def timestamp() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)


def string(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.String(), nullable=nullable)


def contract_source() -> tuple[sa.Column, ...]:
    return (
        string("contract_id"), string("contract_no"),
        sa.Column("source_batch_id", sa.Integer(), nullable=False), string("source_record_no"),
    )


def events(kind: str, key: str, target: str) -> None:
    table = f"otc_{kind}_event"
    op.create_table(
        table, identity(), link(key, target), link("actor_id", "sys_user"), timestamp(),
        string("action"), string("status"), sa.Column("before", sa.JSON()), sa.Column("after", sa.JSON()),
    )
    op.create_index(f"ix_otc_{kind}_event", table, [key, "created_at", "id"])


def upgrade() -> None:
    op.create_table(
        "otc_commitment", identity(), link("workspace_id", "sys_workspace"), *contract_source(),
        string("sales_order_no"), string("signing_customer_name"), string("payer_name"),
        sa.Column("order_batch_id", sa.Integer(), nullable=False), string("order_source_record_no"),
        sa.Column("order_source_position", sa.BigInteger(), nullable=False),
        string("payer_relationship"), string("status"), timestamp(),
        sa.Column("supplier_confirmed_date", sa.Date()),
        sa.Column("factory_expected_completion_date", sa.Date()),
        sa.Column("logistics_in_transit_date", sa.Date()),
        sa.Column("customer_promised_receipt_date", sa.Date(), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "contract_id", "sales_order_no", "order_batch_id", "order_source_position",
        ),
    )
    op.create_index("ix_otc_commitment_scope", "otc_commitment", ["workspace_id", "status", "id"])
    op.create_table(
        "otc_commitment_contact", identity(), link("commitment_id", "otc_commitment"), string("name"),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date()),
        sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from"),
    )
    op.create_index("ix_otc_contact_commitment", "otc_commitment_contact", ["commitment_id", "id"])
    op.create_table(
        "otc_commitment_segment", identity(), link("commitment_id", "otc_commitment"),
        string("segment_no"), string("evidence_reference", nullable=True),
        sa.Column("planned_quantity", sa.Integer(), nullable=False),
        sa.Column("shipped_quantity", sa.Integer(), nullable=False),
        sa.Column("signed_quantity", sa.Integer(), nullable=False),
        sa.Column("completed_on", sa.Date()),
        sa.UniqueConstraint("commitment_id", "segment_no"),
        sa.CheckConstraint("planned_quantity > 0"),
        sa.CheckConstraint("signed_quantity >= 0 AND signed_quantity <= shipped_quantity"),
        sa.CheckConstraint("shipped_quantity <= planned_quantity"),
    )
    op.create_table(
        "otc_commitment_reschedule", identity(), link("commitment_id", "otc_commitment"),
        link("actor_id", "sys_user"), string("evidence_reference"), string("status"), timestamp(),
        sa.Column("old_customer_promised_receipt_date", sa.Date(), nullable=False),
        sa.Column("new_customer_promised_receipt_date", sa.Date(), nullable=False),
    )
    op.create_index(
        "ix_otc_reschedule_commitment", "otc_commitment_reschedule", ["commitment_id", "created_at", "id"],
    )
    events("commitment", "commitment_id", "otc_commitment")
    op.create_table(
        "otc_bank_receipt", identity(), link("workspace_id", "sys_workspace"),
        link("owner_id", "sys_user"), link("department_id", "sys_dept", nullable=True),
        string("bank_transaction_no"), string("payer_name"), string("payer_relationship"),
        string("original_evidence_reference"), string("evidence_reference"), string("status"),
        sa.Column("received_on", sa.Date(), nullable=False), timestamp(),
        sa.Column("received_cents", sa.BigInteger(), nullable=False),
        sa.Column("claimed_cents", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("workspace_id", "bank_transaction_no"),
        sa.CheckConstraint("received_cents > 0 AND claimed_cents BETWEEN 0 AND received_cents"),
        sa.CheckConstraint(
            "(status = 'claimed' AND claimed_cents > 0) OR "
            "(status IN ('unclaimed', 'disabled') AND claimed_cents = 0)"
        ),
    )
    op.create_index("ix_otc_receipt_scope", "otc_bank_receipt", ["workspace_id", "status", "id"])
    op.create_table(
        "otc_bank_claim", identity(), link("receipt_id", "otc_bank_receipt"), link("actor_id", "sys_user"),
        string("evidence_reference"), timestamp(), sa.UniqueConstraint("receipt_id"),
    )
    op.create_table(
        "otc_bank_allocation", identity(), link("claim_id", "otc_bank_claim"), *contract_source(),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("claim_id", "contract_id"), sa.CheckConstraint("amount_cents > 0"),
    )
    op.create_index("ix_otc_allocation_contract", "otc_bank_allocation", ["contract_id", "claim_id"])
    events("receipt", "receipt_id", "otc_bank_receipt")


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.exec_driver_sql(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in _TABLES:
        if db.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)) is not None:
            raise RuntimeError("数据库中已有交付承诺或代付流水，降级会丢失业务记录。")
    for table in reversed(_TABLES):
        op.drop_table(table)
