from datetime import datetime, timedelta
from typing import Any, cast

from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.decision_ports import DecisionReceipt, Notification
from app.modules.im.adapters import provider
from app.modules.im.delivery import WECOM_RECEIPT_WINDOW
from app.modules.im.models import ImCard, ImConfig, ImEmployee, ImReceipt
from app.modules.im.organization import binding_context, history
from app.modules.im.provider import Credentials, PlatformError
from app.modules.system.models import as_utc, utc_now

REFRESH_LEASE = timedelta(seconds=35)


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
    expires = None
    protected = card.send_credential
    card.send_credential = None
    if callback_code is not None and callback_at is not None:
        protected = app.state.credential_cipher.encrypt(callback_code)
        expires = callback_at + WECOM_RECEIPT_WINDOW
    elif protected is not None and card.sent_at is not None:
        expires = as_utc(card.sent_at) + WECOM_RECEIPT_WINDOW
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
        receipt = db.get(ImReceipt, receipt_id, with_for_update=True)
        if receipt is None:
            return "unavailable"
        card = db.get(ImCard, receipt.card_id)
        config = db.get(ImConfig, receipt.config_id)
        if card is None or config is None or not card.remote_id:
            return "unavailable"
        active_attempt = receipt.status == "refreshing"
        if active_attempt and utc_now() - as_utc(receipt.updated_at) < REFRESH_LEASE:
            return "refreshing"
        if receipt.status not in {"pending", "failed", "refreshing"}:
            return receipt.status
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
        if config.provider == "wecom" and status == "refreshing":
            if active_attempt:
                status = "uncertain"
            elif (
                not receipt.credential
                or not receipt.expires_at
                or as_utc(receipt.expires_at) <= utc_now()
            ):
                status = "expired"
        _status(db, receipt, card, status)
        if status != "refreshing" or employee is None:
            db.commit()
            return status
        started = receipt.updated_at
        credentials = Credentials.read(config, app.state.credential_cipher)
        remote_id, member = card.remote_id, employee.external_id
        message = str(receipt.payload["message"])
        credential = (
            app.state.credential_cipher.decrypt(receipt.credential) if receipt.credential else None
        )
        detail = {
            "receipt_id": receipt.id,
            "proposal_id": card.proposal_id,
            "result": receipt.payload["status"],
        }
        workspace, config_id, reference = card.workspace_id, card.config_id, card.reference
        db.commit()
    status = "refreshed"
    try:
        provider(app, credentials).refresh(remote_id, member, message, credential)
    except PlatformError as error:
        status = "uncertain" if credentials.provider == "wecom" and error.uncertain else "failed"
    except (AttributeError, KeyError, TypeError, ValueError):
        status = "uncertain" if credentials.provider == "wecom" else "failed"
    with sessions() as db:
        changed = db.execute(
            update(ImReceipt)
            .where(
                ImReceipt.id == receipt_id,
                ImReceipt.status == "refreshing",
                ImReceipt.updated_at == started,
            )
            .values(
                status=status,
                updated_at=utc_now(),
                **({"credential": None} if status == "refreshed" else {}),
            )
            .returning(ImReceipt.id)
        ).scalar_one_or_none()
        if changed is not None:
            history(
                db,
                workspace,
                None,
                "receipt",
                reference,
                status,
                cast(dict[str, Any], detail),
                config_id,
            )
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
    if any(status == "failed" for status in [refreshed(app, id_) for id_ in pending]):
        raise PlatformError()
