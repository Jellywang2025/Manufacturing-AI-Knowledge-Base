from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class ImConfig(Base):
    __tablename__ = "im_config"
    __table_args__ = (UniqueConstraint("workspace_id", "provider"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    provider: Mapped[str] = mapped_column(String(16))
    tenant_id: Mapped[str] = mapped_column(String(120))
    app_id: Mapped[str] = mapped_column(String(120))
    redirect_uri: Mapped[str] = mapped_column(String(400))
    secrets: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool]
    revision: Mapped[int]
    directory_revision: Mapped[int]
    template_id: Mapped[str | None] = mapped_column(String(120))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_id: Mapped[int | None]


class ImDepartment(Base):
    __tablename__ = "im_department"
    __table_args__ = (UniqueConstraint("config_id", "directory_revision", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    config_id: Mapped[int] = mapped_column(ForeignKey("im_config.id"))
    directory_revision: Mapped[int]
    external_id: Mapped[str] = mapped_column(String(128))
    parent_id: Mapped[str | None] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(160))
    available: Mapped[bool]


class ImEmployee(Base):
    __tablename__ = "im_employee"
    __table_args__ = (
        UniqueConstraint("config_id", "directory_revision", "external_id"),
        UniqueConstraint("config_id", "directory_revision", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    config_id: Mapped[int] = mapped_column(ForeignKey("im_config.id"))
    directory_revision: Mapped[int]
    external_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(160))
    department_ids: Mapped[list[str]] = mapped_column(JSON)
    available: Mapped[bool]
    status: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"), index=True)
    dept_id: Mapped[int | None] = mapped_column(ForeignKey("sys_dept.id"))
    role_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    data_scope: Mapped[str | None] = mapped_column(String(24))
    revision: Mapped[int]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OAuthState(Base):
    __tablename__ = "im_oauth_state"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    browser_digest: Mapped[str] = mapped_column(String(64))
    config_id: Mapped[int] = mapped_column(ForeignKey("im_config.id"))
    revision: Mapped[int]
    card_id: Mapped[int | None] = mapped_column(ForeignKey("im_card.id"))
    purpose: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ImCard(Base):
    __tablename__ = "im_card"
    __table_args__ = (
        UniqueConstraint("config_id", "proposal_id", "user_id", "version"),
        UniqueConstraint("config_id", "remote_id"),
        Index("ix_im_card_workspace_status", "workspace_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    config_id: Mapped[int] = mapped_column(ForeignKey("im_config.id"))
    config_revision: Mapped[int]
    employee_id: Mapped[int] = mapped_column(ForeignKey("im_employee.id"))
    binding_revision: Mapped[int]
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    proposal_id: Mapped[int]
    version: Mapped[int]
    fact_version: Mapped[str] = mapped_column(String(120))
    actions: Mapped[list[str]] = mapped_column(JSON)
    reference: Mapped[str] = mapped_column(String(160))
    handle: Mapped[str] = mapped_column(String(64), unique=True)
    remote_id: Mapped[str | None] = mapped_column(String(160))
    replaces_id: Mapped[int | None] = mapped_column(ForeignKey("im_card.id"))
    status: Mapped[str] = mapped_column(String(24))
    send_claim: Mapped[str | None] = mapped_column(String(36))
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    send_credential: Mapped[str | None] = mapped_column(Text)
    credential_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    form_code_key: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImReceipt(Base):
    __tablename__ = "im_receipt"
    __table_args__ = (UniqueConstraint("config_id", "request_key"), UniqueConstraint("card_id"))

    id: Mapped[int] = mapped_column(primary_key=True)
    config_id: Mapped[int] = mapped_column(ForeignKey("im_config.id"))
    card_id: Mapped[int] = mapped_column(ForeignKey("im_card.id"))
    request_key: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    credential: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24))
    reopen_action: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ImDeniedClick(Base):
    __tablename__ = "im_denied_click"

    card_id: Mapped[int] = mapped_column(ForeignKey("im_card.id"), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(128), primary_key=True)


class FormGrant(Base):
    __tablename__ = "im_form_grant"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("im_card.id"), index=True)
    auth_version: Mapped[int]
    binding_revision: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("im_receipt.id"))


class ImHistory(Base):
    __tablename__ = "im_history"
    __table_args__ = (Index("ix_im_history_workspace_time", "workspace_id", "created_at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    config_id: Mapped[int | None] = mapped_column(ForeignKey("im_config.id"))
    kind: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    detail: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
