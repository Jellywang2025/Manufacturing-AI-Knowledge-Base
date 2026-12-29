from datetime import datetime
from secrets import token_hex

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.decision_ports import DecisionReceipt, Notification
from app.modules.im.adapters import provider
from app.modules.im.delivery import (
    SEND_LEASE,
    WECOM_RECEIPT_WINDOW,
    finish_update_slot,
    origin,
    update_slot,
)
from app.modules.im.models import ImCard, ImConfig, ImEmployee, ImReceipt
from app.modules.im.organization import binding_context, history
from app.modules.im.provider import Credentials, PlatformError, ReceiptView
from app.modules.system.models import as_utc, utc_now


def enqueue(
    db: Session,
    app: FastAPI,
    card: ImCard,
    key: str,
    payload: DecisionReceipt,
    *,
    callback_code: str | None = None,
    callback_at: datetime | None = None,
) -> ImReceipt:
    protected, expires = card.send_credential, card.credential_expires_at
    if callback_code is not None and callback_at is not None:
        if protected and app.state.credential_cipher.decrypt(protected) == callback_code:
            card.send_credential, card.credential_expires_at = None, None
        protected = app.state.credential_cipher.encrypt(callback_code)
        expires = callback_at + WECOM_RECEIPT_WINDOW
    else:
        card.send_credential, card.credential_expires_at = None, None
    receipt = ImReceipt(
        config_id=card.config_id,
        card_id=card.id,
        request_key=key,
        payload=payload.model_dump(mode="json"),
        credential=protected,
        expires_at=expires,
        status="pending",
    )
    db.add(receipt)
    db.flush()
    history(
        db,
        card.workspace_id,
        card.user_id,
        "receipt",
        card.reference,
        "pending",
        {
            "receipt_id": receipt.id,
            "proposal_id": card.proposal_id,
            "result": payload.status,
        },
        card.config_id,
    )
    return receipt


def refreshed(app: FastAPI, receipt_id: int) -> str:
    sessions: sessionmaker[Session] = app.state.session_factory
    with sessions() as db:
        card_id = db.scalar(select(ImReceipt.card_id).where(ImReceipt.id == receipt_id))
        if card_id is None:
            return "unavailable"
        card = db.get(ImCard, card_id, with_for_update=True, populate_existing=True)
        receipt = db.get(ImReceipt, receipt_id, with_for_update=True, populate_existing=True)
        if card is None or receipt is None:
            return "unavailable"
        if receipt.status not in {"pending", "failed", "refreshing"}:
            return receipt.status
        config = db.get(ImConfig, receipt.config_id)
        if config is None:
            return "unavailable"
        if card.status == "superseded" or not card.remote_id:
            _status(db, receipt, card, "superseded")
            db.commit()
            return "superseded"
        now = utc_now()
        slot = update_slot(card, now)
        if slot == "busy":
            return "refreshing"
        if slot == "uncertain":
            _status(db, receipt, card, "uncertain")
            db.commit()
            return "uncertain"
        employee = db.get(ImEmployee, card.employee_id, populate_existing=True)
        status = "refreshing"
        try:
            if (
                employee is None
                or employee.user_id != card.user_id
                or employee.revision != card.binding_revision
                or config.revision != card.config_revision
            ):
                raise HTTPException(403)
            binding_context(db, config, employee)
        except HTTPException:
            status = "unavailable"
        if (
            config.provider == "wecom"
            and status == "refreshing"
            and (
                not receipt.credential
                or not receipt.expires_at
                or as_utc(receipt.expires_at) <= now
            )
        ):
            status = "expired"
        _status(db, receipt, card, status)
        if status != "refreshing" or employee is None:
            db.commit()
            return status
        claim = token_hex(16)
        card.send_claim, card.claim_until = claim, now + SEND_LEASE
        credentials = Credentials.read(config, app.state.credential_cipher)
        remote_id = card.remote_id
        view = ReceiptView(
            employee.external_id,
            card.handle,
            card.reference,
            origin(credentials.redirect) + f"/im/cards/{card.handle}/detail",
            str(receipt.payload["message"]),
        )
        credential = (
            app.state.credential_cipher.decrypt(receipt.credential) if receipt.credential else None
        )
        db.commit()
    status = "refreshed"
    try:
        provider(app, credentials).refresh(remote_id, view, credential)
    except PlatformError as error:
        status = "uncertain" if error.uncertain else "failed"
    except (AttributeError, KeyError, TypeError, ValueError):
        status = "uncertain"
    with sessions() as db:
        card = db.get(ImCard, card_id, with_for_update=True)
        receipt = db.get(ImReceipt, receipt_id, with_for_update=True)
        if (
            card is not None
            and receipt is not None
            and finish_update_slot(card, claim, uncertain=status == "uncertain")
        ):
            if status in {"refreshed", "uncertain"}:
                receipt.credential = None
            if status == "refreshed" and credentials.provider == "wecom":
                receipt.reopen_action = True
            _status(db, receipt, card, status)
            db.commit()
    return status


def _status(db: Session, receipt: ImReceipt, card: ImCard, status: str) -> None:
    receipt.status, receipt.updated_at = status, utc_now()
    if status != "refreshing":
        history(
            db,
            card.workspace_id,
            None,
            "receipt",
            card.reference,
            status,
            {
                "receipt_id": receipt.id,
                "proposal_id": card.proposal_id,
                "result": receipt.payload["status"],
            },
            card.config_id,
        )


def refresh_decided(app: FastAPI, notice: Notification) -> None:
    sessions: sessionmaker[Session] = app.state.session_factory
    with sessions() as db:
        cards = list(
            db.scalars(
                select(ImCard)
                .where(
                    ImCard.workspace_id == notice.workspace_id,
                    ImCard.proposal_id == notice.proposal_id,
                    ImCard.user_id == notice.recipient_id,
                    ImCard.version < notice.version,
                    ImCard.status == "sent",
                )
                .order_by(ImCard.id)
                .with_for_update()
            )
        )
        pending = []
        for card in cards:
            receipt = db.scalar(select(ImReceipt).where(ImReceipt.card_id == card.id))
            if receipt is None:
                receipt = enqueue(
                    db,
                    app,
                    card,
                    f"event:{notice.event_id}:{card.id}",
                    DecisionReceipt(
                        proposal_id=notice.proposal_id,
                        version=notice.version,
                        status="decided",
                        message="此提案已处置",
                        event_id=notice.event_id,
                    ),
                )
            pending.append(receipt.id)
        db.commit()
    if any(
        status in {"failed", "refreshing"} for status in [refreshed(app, id_) for id_ in pending]
    ):
        raise PlatformError()
