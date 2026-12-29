"""持久业务事件经同一事务进入已有 Worker 队列。"""

from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Protocol

from pydantic import JsonValue
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.decision_ports import Risk
from app.infra.worker_queue import enqueue
from app.modules.harness.models import Outbox, Publication

KIND = "harness_event"


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class EventBusPort(Protocol):
    def emit(
        self, db: Session, workspace_id: int, event_type: str, event_id: str,
        payload: dict[str, JsonValue], *, now: datetime, proposal_id: int | None = None,
        available_at: datetime | None = None,
    ) -> bool: ...


class ExternalTransport(Protocol):
    def publish(self, *, workspace_id: int, event_id: str, event_type: str,
                payload: dict[str, JsonValue]) -> None: ...


def insert_for(db: Session):
    return pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert


class PgEventBus:
    def emit(
        self, db: Session, workspace_id: int, event_type: str, event_id: str,
        payload: dict[str, JsonValue], *, now: datetime, proposal_id: int | None = None,
        available_at: datetime | None = None,
    ) -> bool:
        due = available_at or now
        identifier = db.scalar(insert_for(db)(Outbox).values(
            workspace_id=workspace_id, proposal_id=proposal_id, event_type=event_type,
            event_id=event_id, payload=payload, available_at=due,
        ).on_conflict_do_nothing(index_elements=["workspace_id", "event_id"]).returning(Outbox.id))
        if identifier is None:
            return False
        row = db.get_one(Outbox, identifier)
        queue_event(db, row)
        return True


def queue_event(db: Session, event: Outbox) -> None:
    event.task_id = enqueue(db, event.workspace_id, KIND, {"outbox_id": event.id}, now=utc(event.available_at))


def advance_publication(db: Session, workspace: int, invalidate: AbstractSet[str]) -> int:
    cash = int("receivable" in invalidate)
    delivery = int("commitment" in invalidate)
    return db.execute(insert_for(db)(Publication).values(
        workspace_id=workspace, revision=1, cash_epoch=cash, delivery_epoch=delivery,
    ).on_conflict_do_update(index_elements=["workspace_id"], set_={
        "revision": Publication.revision + 1,
        "cash_epoch": Publication.cash_epoch + cash,
        "delivery_epoch": Publication.delivery_epoch + delivery,
    })
        .returning(Publication.revision)).scalar_one()


def lock_publication(db: Session, workspace: int, *, write: bool = False) -> Publication:
    db.execute(insert_for(db)(Publication).values(
        workspace_id=workspace, revision=0, cash_epoch=0, delivery_epoch=0,
    ).on_conflict_do_nothing(index_elements=["workspace_id"]))
    return db.get_one(Publication, workspace, with_for_update={"read": not write}, populate_existing=True)


def source_epoch(publication: Publication, risk: Risk) -> int:
    return publication.cash_epoch if risk == "receivable" else publication.delivery_epoch
