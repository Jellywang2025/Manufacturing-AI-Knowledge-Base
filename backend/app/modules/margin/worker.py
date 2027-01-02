from collections.abc import Iterable

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infra.worker_queue import Claim, Queue, enqueue, finish
from app.modules.margin.models import Cost
from app.modules.margin.query import get_policy
from app.modules.margin.service import lock_cost, refresh, workspace_guard
from app.modules.system.service import audit
from app.spec07_ports import StopPort

KINDS = ("margin_recheck", "margin_policy_recheck")


def schedule_orders(db: Session, workspace_id: int, order_nos: Iterable[str] | None) -> int:
    """从已识别受影响的原单发布同事务重评，变更旧归属时同时传新旧两端。"""
    keys = tuple(order_nos or ())
    if not keys or any(not isinstance(key, str) or not key.strip() or len(key) > 120 for key in keys):
        audit(db, None, workspace_id, "margin.recheck_denied", after={"reason": "missing_order_key"})
        return 0
    for key in sorted(set(keys)):
        enqueue(db, workspace_id, "margin_recheck", {"order_no": key})
    return len(set(keys))


def schedule_assignee_changes(db: Session, workspace_id: int, user_ids: set[int]) -> int:
    if not user_ids:
        return 0
    keys = db.scalars(select(Cost.order_no).where(
        Cost.workspace_id == workspace_id, Cost.assignee_id.in_(user_ids),
        Cost.evaluated_fact.is_not(None), Cost.follow_up == "pending",
    )).all()
    return schedule_orders(db, workspace_id, keys) if keys else 0


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    stops: StopPort = app.state.stops
    workspace = claim.workspace_id
    with queue.factory.begin() as db:
        task = queue.owned(db, claim)
        if task is None:
            return
        workspace_guard(db, workspace, read=True)
        if claim.kind == "margin_policy_recheck":
            # 只有明确的裁决变更可发起分页重评。原单事件永远只读一个键。
            version = claim.payload.get("policy_version")
            cursor = claim.payload.get("after", "")
            if isinstance(version, int) and isinstance(cursor, str) and get_policy(db, workspace).version == version:
                keys = db.scalars(select(Cost.order_no).where(
                    Cost.workspace_id == workspace, Cost.order_no > cursor,
                ).order_by(Cost.order_no).limit(501)).all()
                for number in keys[:500]:
                    enqueue(db, workspace, "margin_recheck", {"order_no": number})
                if len(keys) > 500:
                    enqueue(db, workspace, claim.kind, {"policy_version": version, "after": keys[499]})
        else:
            number = claim.payload.get("order_no")
            if not isinstance(number, str) or not number.strip() or len(number) > 120:
                audit(db, None, workspace, "margin.recheck_denied", after={"reason": "missing_order_key"})
                finish(task, "FAILED", "订单键无效")
                return
            if (cost := lock_cost(db, workspace, number)) is not None:
                refresh(db, stops, cost)
        finish(task, "SUCCEEDED")
