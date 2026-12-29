from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class Commitment(Base):
    __tablename__ = "otc_commitment"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "contract_id", "sales_order_no", "order_batch_id", "order_source_position",
        ),
        Index("ix_otc_commitment_scope", "workspace_id", "status", "id"),
        Index("ix_otc_commitment_harness_scan", "workspace_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    contract_id: Mapped[str]
    contract_no: Mapped[str]
    source_batch_id: Mapped[int]
    source_record_no: Mapped[str]
    sales_order_no: Mapped[str]
    order_batch_id: Mapped[int]
    order_source_record_no: Mapped[str]
    order_source_position: Mapped[int] = mapped_column(BigInteger)
    signing_customer_name: Mapped[str]
    payer_name: Mapped[str]
    payer_relationship: Mapped[str]
    supplier_confirmed_date: Mapped[date | None]
    factory_expected_completion_date: Mapped[date | None]
    logistics_in_transit_date: Mapped[date | None]
    customer_promised_receipt_date: Mapped[date]
    priority: Mapped[bool | None]
    status: Mapped[str] = mapped_column(default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Contact(Base):
    __tablename__ = "otc_commitment_contact"
    __table_args__ = (
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from"),
        Index("ix_otc_contact_commitment", "commitment_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    commitment_id: Mapped[int] = mapped_column(ForeignKey("otc_commitment.id"))
    name: Mapped[str]
    effective_from: Mapped[date]
    effective_to: Mapped[date | None]


class Segment(Base):
    __tablename__ = "otc_commitment_segment"
    __table_args__ = (
        UniqueConstraint("commitment_id", "segment_no"),
        CheckConstraint("planned_quantity > 0"),
        CheckConstraint("signed_quantity >= 0 AND signed_quantity <= shipped_quantity"),
        CheckConstraint("shipped_quantity <= planned_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    commitment_id: Mapped[int] = mapped_column(ForeignKey("otc_commitment.id"))
    segment_no: Mapped[str]
    planned_quantity: Mapped[int]
    shipped_quantity: Mapped[int] = mapped_column(default=0)
    signed_quantity: Mapped[int] = mapped_column(default=0)
    completed_on: Mapped[date | None]
    evidence_reference: Mapped[str | None]


class Reschedule(Base):
    __tablename__ = "otc_commitment_reschedule"
    __table_args__ = (Index("ix_otc_reschedule_commitment", "commitment_id", "created_at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    commitment_id: Mapped[int] = mapped_column(ForeignKey("otc_commitment.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    old_customer_promised_receipt_date: Mapped[date]
    new_customer_promised_receipt_date: Mapped[date]
    evidence_reference: Mapped[str]
    status: Mapped[str] = mapped_column(default="negotiated")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BankReceipt(Base):
    __tablename__ = "otc_bank_receipt"
    __table_args__ = (
        UniqueConstraint("workspace_id", "bank_transaction_no"),
        CheckConstraint("received_cents > 0 AND claimed_cents BETWEEN 0 AND received_cents"),
        CheckConstraint(
            "(status = 'claimed' AND claimed_cents > 0) OR "
            "(status IN ('unclaimed', 'disabled') AND claimed_cents = 0)"
        ),
        Index("ix_otc_receipt_scope", "workspace_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    owner_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    department_id: Mapped[int | None] = mapped_column(ForeignKey("sys_dept.id"))
    bank_transaction_no: Mapped[str]
    received_on: Mapped[date]
    received_cents: Mapped[int] = mapped_column(BigInteger)
    claimed_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    payer_name: Mapped[str]
    payer_relationship: Mapped[str]
    original_evidence_reference: Mapped[str]
    evidence_reference: Mapped[str]
    status: Mapped[str] = mapped_column(default="unclaimed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BankClaim(Base):
    __tablename__ = "otc_bank_claim"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("otc_bank_receipt.id"), unique=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    evidence_reference: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Allocation(Base):
    __tablename__ = "otc_bank_allocation"
    __table_args__ = (
        UniqueConstraint("claim_id", "contract_id"),
        CheckConstraint("amount_cents > 0"),
        Index("ix_otc_allocation_contract", "contract_id", "claim_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    claim_id: Mapped[int] = mapped_column(ForeignKey("otc_bank_claim.id"))
    contract_id: Mapped[str]
    contract_no: Mapped[str]
    source_batch_id: Mapped[int]
    source_record_no: Mapped[str]
    amount_cents: Mapped[int] = mapped_column(BigInteger)


class CommitmentEvent(Base):
    __tablename__ = "otc_commitment_event"
    __table_args__ = (Index("ix_otc_commitment_event", "commitment_id", "created_at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    commitment_id: Mapped[int] = mapped_column(ForeignKey("otc_commitment.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    action: Mapped[str]
    status: Mapped[str]
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ReceiptEvent(Base):
    __tablename__ = "otc_receipt_event"
    __table_args__ = (Index("ix_otc_receipt_event", "receipt_id", "created_at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("otc_bank_receipt.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    action: Mapped[str]
    status: Mapped[str]
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
