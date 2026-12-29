from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base


class Publication(Base):
    __tablename__ = "harness_publication"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    revision: Mapped[int]
    cash_epoch: Mapped[int]
    delivery_epoch: Mapped[int]


class Proposal(Base):
    __tablename__ = "harness_proposal"
    __table_args__ = (
        Index("ix_harness_proposal_inbox", "workspace_id", "assignee_id", "status", "updated_at", "id"),
        Index("ix_harness_proposal_escalated", "workspace_id", "escalated_to_id", "status", "id"),
        Index("ix_harness_proposal_source", "workspace_id", "risk", "object_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    risk: Mapped[str] = mapped_column(String(16))
    object_id: Mapped[str] = mapped_column(String(705))
    source_label: Mapped[str]
    assignee_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    escalation_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    escalated_to_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    prior_proposal_id: Mapped[int | None] = mapped_column(ForeignKey("harness_proposal.id"))
    source_epoch: Mapped[int]
    source_scope: Mapped[str] = mapped_column(String(64))
    source_needs_claim: Mapped[bool]
    version: Mapped[int]
    fact_version: Mapped[str] = mapped_column(String(64))
    rule: Mapped[list[JsonValue]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24))
    level: Mapped[str] = mapped_column(String(8))
    facts: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    impact: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    options: Mapped[list[dict[str, JsonValue]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_cycle: Mapped[int]

    @property
    def is_open(self) -> bool:
        return self.status in ("pending", "snoozed")


class HistoryEntry(Base):
    __tablename__ = "harness_decision"
    __table_args__ = (Index("ix_harness_decision_history", "proposal_id", "at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("harness_proposal.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24))
    action: Mapped[str] = mapped_column(String(24))
    before: Mapped[dict[str, JsonValue] | None] = mapped_column(JSON)
    after: Mapped[dict[str, JsonValue]] = mapped_column(JSON)


class Outbox(Base):
    __tablename__ = "harness_outbox"
    __table_args__ = (
        UniqueConstraint("workspace_id", "event_id"),
        Index("ix_harness_outbox_pending", "completed_at", "available_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    proposal_id: Mapped[int | None]
    event_id: Mapped[str] = mapped_column(String(120))
    event_type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    task_id: Mapped[int | None]


class Followup(Base):
    __tablename__ = "harness_followup"
    __table_args__ = (
        UniqueConstraint("workspace_id", "event_id"),
        Index("ix_harness_followup_recipient", "workspace_id", "recipient_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("harness_proposal.id"))
    recipient_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    event_id: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
