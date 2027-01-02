"""由现有 Worker 领取、续租和结束 Harness 任务。"""

from datetime import datetime, time, timedelta
from typing import Literal, cast

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.decision_ports import Notification, NotificationPort, Risk
from app.infra.worker_queue import Claim, Queue, Timer, finish, ticks
from app.modules.harness import followups
from app.modules.harness.events import ExternalTransport, insert_for
from app.modules.harness.models import Outbox, Proposal
from app.modules.harness.service import Decisions, history_payload, recipient_context, record
from app.modules.harness.source_events import RISKS
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.otc.models import Commitment
from app.modules.system.models import Workspace

TIMER = "harness_business_day"
COMMITMENT_PAGE_SIZE = 2000


def queue_due(app: FastAPI, queue: Queue) -> None:
    """跨业务日重评自然到期，定点提醒直接使用队列的 available_at。"""
    decisions: Decisions = app.state.harness
    if decisions.rules is None:
        return
    now = queue.clock()
    current = ticks(now)
    with queue.factory.begin() as db:
        row = db.get(Timer, TIMER)
        if row is not None and row.next_run_at > current:
            return
        db.execute(insert_for(db)(Timer).values(
            name=TIMER, interval_seconds=86_400, next_run_at=current,
        ).on_conflict_do_nothing(index_elements=["name"]))
        timer = db.scalar(select(Timer).where(
            Timer.name == TIMER, Timer.next_run_at <= current,
        ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
        if timer is None:
            return
        business_day = now.astimezone(BUSINESS_TZ).date()
        for workspace in db.scalars(select(Workspace.id).order_by(Workspace.id)):
            for risk in RISKS:
                decisions.bus.emit(db, workspace, "source.business_day", f"day:{business_day}:{risk}",
                                   {"risk": risk}, now=now)
        following_day = datetime.combine(business_day + timedelta(days=1), time.min, BUSINESS_TZ)
        timer.next_run_at = ticks(following_day)


def scheduled_notice(
    db: Session, decisions: Decisions, event: Outbox, row: Proposal, now: datetime,
) -> tuple[str, int] | None:
    if not row.is_open or row.reminder_cycle != event.payload.get("cycle"):
        return None
    if event.event_type == "proposal.resume":
        if row.status != "snoozed":
            return None
        before = history_payload(row)
        row.status, row.remind_at, row.updated_at = "pending", None, now
        row.version += 1
        row.reminder_cycle += 1
        record(db, row, now, "resumed", before)
        decisions.reminders(db, row, now)
        return "reminder", row.assignee_id
    if row.level != "high" or row.status != "pending":
        return None
    if event.event_type == "proposal.escalated":
        recipient = decisions.escalation(db, row, now)
        if recipient is not None:
            row.escalation_id = recipient
            row.escalated_to_id = recipient
            record(db, row, now, "escalated", details={"抄送对象": recipient})
            return "escalated", recipient
        return None
    record(db, row, now, "reminded")
    return "reminder", row.assignee_id


def stage_delivery(db: Session, decisions: Decisions, event: Outbox, now: datetime) -> Notification | None:
    # 通知事件可以在外部调用后重新投递，状态推进与目标在调用前固化。
    cached = event.payload.get("delivery")
    if cached is False:
        return None
    if isinstance(cached, dict):
        version = int(cast(int, cached["version"]))
        if cached["kind"] == "escalated":
            # 退避期间同单可合并换版。只沿用同一周期的抄送人和事件键，不重复推进升级。
            current = db.scalar(select(Proposal.version).where(
                Proposal.id == event.proposal_id, Proposal.workspace_id == event.workspace_id,
                Proposal.status == "pending", Proposal.level == "high",
                Proposal.reminder_cycle == event.payload.get("cycle"),
                Proposal.escalated_to_id == cached["recipient"],
            ))
            if current is None:
                return None
            version = current
        return Notification(
            event.event_id, event.workspace_id, int(cast(int, event.proposal_id)), version,
            int(cast(int, cached["recipient"])), cast(Literal["created", "reminder", "escalated", "transferred", "decided"], cached["kind"]),
        )
    row = db.scalar(select(Proposal).where(
        Proposal.id == event.proposal_id, Proposal.workspace_id == event.workspace_id,
    ).with_for_update().execution_options(populate_existing=True))
    target: tuple[str, int] | None = None
    if row is not None:
        if event.event_type in ("proposal.reminder", "proposal.escalated", "proposal.resume"):
            target = scheduled_notice(db, decisions, event, row, now)
        elif event.event_type in ("proposal.created", "proposal.updated") and row.is_open:
            target = ("created", row.assignee_id)
        elif (
            event.event_type == "proposal.transferred" and row.is_open
            and event.payload.get("recipient_id") == row.assignee_id
        ):
            target = ("transferred", row.assignee_id)
        elif event.event_type in ("proposal.approved", "proposal.exception"):
            if event.event_type == "proposal.approved" and row.risk in ("receivable", "commitment"):
                followups.create(db, row, event, now)
            target = ("decided", int(cast(int, event.payload["recipient_id"])))
    if row is None or target is None:
        event.payload = {**event.payload, "delivery": False}
        return None
    kind, recipient = target
    event.payload = {**event.payload, "delivery": {"kind": kind, "recipient": recipient, "version": row.version}}
    return Notification(
        event.event_id, event.workspace_id, row.id, row.version, recipient,
        cast(Literal["created", "reminder", "escalated", "transferred", "decided"], kind),
    )


def currently_deliverable(db: Session, decisions: Decisions, notice: Notification) -> bool:
    risk = db.scalar(select(Proposal.risk).where(
        Proposal.id == notice.proposal_id, Proposal.workspace_id == notice.workspace_id,
    ))
    if risk is None:
        return False
    actor = recipient_context(db, notice.workspace_id, notice.recipient_id, cast(Risk, risk))
    if actor is None:
        return False
    try:
        card = decisions.get(db, actor, notice.proposal_id)
    except HTTPException as error:
        if error.status_code not in (401, 403, 404):
            raise
        return False
    return bool(card.actions) or notice.kind in ("escalated", "decided")


def consume(
    db: Session, decisions: Decisions, event: Outbox, now: datetime,
) -> Notification | None:
    if event.event_type.startswith("source."):
        risk = cast(Risk, event.payload["risk"])
        selected = event.payload.get("keys")
        keys = {str(key) for key in selected} if isinstance(selected, list) else None
        if risk == "commitment" and keys is None:
            scan_commitment_page(db, decisions, event, now)
        else:
            decisions.scan(db, event.workspace_id, risk, keys)
        return None
    if event.event_type == "proposal.recalculate":
        info = db.execute(select(Proposal.risk, Proposal.object_id).where(
            Proposal.workspace_id == event.workspace_id, Proposal.id == event.proposal_id,
        )).one_or_none()
        if info is not None:
            decisions.scan(db, event.workspace_id, cast(Risk, info.risk), {info.object_id})
        return None
    return stage_delivery(db, decisions, event, now)


def scan_commitment_page(db: Session, decisions: Decisions, event: Outbox, now: datetime) -> None:
    if decisions.rules is None:
        return
    cursor = cast(int, event.payload.get("cursor", 0))
    root = cast(int, event.payload.get("root", event.id))
    keys = db.scalars(select(Commitment.id).where(
        Commitment.workspace_id == event.workspace_id, Commitment.id > cursor,
    ).order_by(Commitment.id).limit(COMMITMENT_PAGE_SIZE + 1)).all()
    page = keys[:COMMITMENT_PAGE_SIZE]
    decisions.scan(db, event.workspace_id, "commitment", {str(key) for key in page})
    if len(keys) > len(page):
        last = page[-1]
        decisions.bus.emit(db, event.workspace_id, "source.commitment_page", f"commitment-page:{root}:{last}",
                           {"risk": "commitment", "root": root, "cursor": last}, now=now)


def publish_for_claim(queue: Queue, claim: Claim, transport: ExternalTransport) -> bool:
    with queue.factory.begin() as db:
        if queue.owned(db, claim) is None:
            return False
        event = db.get(Outbox, claim.payload["outbox_id"])
        if (
            event is None or event.workspace_id != claim.workspace_id
            or event.completed_at is not None or event.payload.get("broker_sent") is True
        ):
            return True
        envelope = event.workspace_id, event.event_id, event.event_type, dict(event.payload)
    # 消息发出时不持任何数据库锁。租约中断重传沿用同一幂等键。
    transport.publish(workspace_id=envelope[0], event_id=envelope[1], event_type=envelope[2], payload=envelope[3])
    with queue.factory.begin() as db:
        if queue.owned(db, claim) is None:
            return False
        event = db.get_one(Outbox, claim.payload["outbox_id"])
        event.payload = {**event.payload, "broker_sent": True}
    return True


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    decisions: Decisions = app.state.harness
    provider: NotificationPort | None = getattr(app.state, "im", None)
    transport: ExternalTransport | None = app.state.harness_transport
    if transport is not None and not publish_for_claim(queue, claim, transport):
        return
    with queue.factory.begin() as db:
        task = queue.owned(db, claim)
        if task is None:
            return
        event = db.scalar(select(Outbox).where(
            Outbox.id == claim.payload["outbox_id"], Outbox.workspace_id == claim.workspace_id,
        ).with_for_update().execution_options(populate_existing=True))
        if event is None or event.completed_at is not None:
            finish(task, "SUCCEEDED")
            return
        now = queue.clock()
        notice = consume(db, decisions, event, now)
        if provider is None or notice is None:
            event.completed_at = now
            finish(task, "SUCCEEDED")
            return
    # HTTP 与外部消息中间件只在提交后访问。重试沿用同一事件标识。
    if provider is not None and notice is not None:
        with queue.factory() as db:
            deliver = currently_deliverable(db, decisions, notice)
        if deliver:
            provider.notify(notice)
    with queue.factory.begin() as db:
        if (task := queue.owned(db, claim)) is not None:
            event = db.get_one(Outbox, claim.payload["outbox_id"])
            event.completed_at = queue.clock()
            finish(task, "SUCCEEDED")
