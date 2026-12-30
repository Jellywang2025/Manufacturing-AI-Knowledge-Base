"""本地连接器版本、业务意图、分步外发和回执台账。"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.external_actions.schemas import CredentialScope
from app.modules.system.models import utc_now
from app.spec07_ports import JsonObject


class Control(Base):
    __tablename__ = "external_control"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    version: Mapped[int]
    mode: Mapped[str] = mapped_column(String(16))
    halted: Mapped[bool] = mapped_column(Boolean)


class ControlHistory(Base):
    __tablename__ = "external_control_history"
    __table_args__ = (
        UniqueConstraint("workspace_id", "version", name="uq_external_control_history_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("external_control.workspace_id"))
    version: Mapped[int]
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    before: Mapped[JsonObject] = mapped_column(JSON)
    after: Mapped[JsonObject] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Connector(Base):
    __tablename__ = "external_connector"
    __table_args__ = (
        UniqueConstraint("workspace_id", "code", name="uq_external_connector_code"),
        Index(
            "ix_external_connector_binding", "workspace_id", "datasource_id", "datasource_version"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    code: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(32))
    version: Mapped[int]
    settings: Mapped[JsonObject] = mapped_column(JSON)
    credentials: Mapped[str] = mapped_column(Text)
    credential_scope: Mapped[CredentialScope | None] = mapped_column(JSON(none_as_null=True))
    enabled: Mapped[bool]
    verified: Mapped[bool]
    datasource_id: Mapped[int | None] = mapped_column(ForeignKey("ingestion_datasource.id"))
    datasource_version: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ConnectorHistory(Base):
    __tablename__ = "external_connector_history"
    __table_args__ = (
        UniqueConstraint("connector_id", "version", name="uq_external_connector_history_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    connector_id: Mapped[int] = mapped_column(ForeignKey("external_connector.id"))
    version: Mapped[int]
    status: Mapped[str] = mapped_column(String(24))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    snapshot: Mapped[JsonObject] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Grant(Base):
    __tablename__ = "external_grant"
    __table_args__ = (
        Index(
            "ix_external_grant_lookup",
            "workspace_id",
            "connector_id",
            "connector_version",
            "action",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    connector_id: Mapped[int] = mapped_column(ForeignKey("external_connector.id"))
    connector_version: Mapped[int]
    action: Mapped[str] = mapped_column(String(32))
    object_type: Mapped[str] = mapped_column(String(24))
    max_amount: Mapped[Decimal] = mapped_column(Numeric(28, 6))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    authority: Mapped[str] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Run(Base):
    __tablename__ = "external_run"
    __table_args__ = (
        UniqueConstraint("workspace_id", "idempotency_key", name="uq_external_run_request"),
        UniqueConstraint("workspace_id", "intent", name="uq_external_run_intent"),
        Index("ix_external_run_page", "workspace_id", "created_at", "id"),
        Index("ix_external_run_status_page", "workspace_id", "status", "created_at", "id"),
        Index("ix_external_run_order", "workspace_id", "order_no"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    order_no: Mapped[str] = mapped_column(String(120))
    contract_no: Mapped[str] = mapped_column(String(120))
    source_batch: Mapped[int]
    source_position: Mapped[int]
    source_department: Mapped[int | None]
    source_owner: Mapped[int | None]
    amount: Mapped[Decimal] = mapped_column(Numeric(28, 6))
    source_version: Mapped[str] = mapped_column(String(64))
    source_mapping_id: Mapped[int | None]
    source_witness: Mapped[str | None] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(120))
    intent: Mapped[str] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(16))
    control_version: Mapped[int]
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[int]
    stop_reason: Mapped[str | None] = mapped_column(String(160))
    operator_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    authority: Mapped[str] = mapped_column(Text)
    approval: Mapped[str | None] = mapped_column(Text)
    m6_review_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    proposal_id: Mapped[int | None]
    task_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Step(Base):
    __tablename__ = "external_step"
    __table_args__ = (
        UniqueConstraint("run_id", "position", name="uq_external_step_position"),
        UniqueConstraint("workspace_id", "business_key", name="uq_external_step_business"),
        UniqueConstraint("external_no", name="uq_external_step_outbound"),
        Index(
            "ix_external_step_echo",
            "workspace_id",
            "datasource_id",
            "datasource_version",
            "receipt_no",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("external_run.id"))
    workspace_id: Mapped[int]
    connector_id: Mapped[int] = mapped_column(ForeignKey("external_connector.id"))
    connector_version: Mapped[int]
    position: Mapped[int]
    action: Mapped[str] = mapped_column(String(32))
    business_key: Mapped[str | None] = mapped_column(String(64))
    external_no: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(String(160))
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    owner_name: Mapped[str | None] = mapped_column(String(120))
    receipt_no: Mapped[str | None] = mapped_column(String(160))
    target_snapshot: Mapped[str | None] = mapped_column(Text)
    datasource_id: Mapped[int | None]
    datasource_version: Mapped[int | None]
    fingerprint: Mapped[str | None] = mapped_column(String(160))
    modified_at: Mapped[int | None] = mapped_column(BigInteger)
    fields: Mapped[JsonObject | None] = mapped_column(JSON)
    attempt: Mapped[int]
    dispatch_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    absence_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    absence_target_snapshot: Mapped[str | None] = mapped_column(Text)


class RunEvent(Base):
    __tablename__ = "external_run_event"
    __table_args__ = (UniqueConstraint("run_id", "version", name="uq_external_run_event_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("external_run.id"))
    version: Mapped[int]
    status: Mapped[str] = mapped_column(String(16))
    event: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    step_id: Mapped[int | None] = mapped_column(ForeignKey("external_step.id"))
    snapshot: Mapped[JsonObject] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
