"""历史截止快照与影子人工对照。这里没有平台操作。"""

from datetime import datetime

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.external_actions.models import Connector, ConnectorHistory, Grant, Run, RunEvent
from app.modules.external_actions.orders import Order, action_scope
from app.modules.external_actions.schemas import StepInput
from app.modules.external_actions.versions import stamp
from app.modules.system.models import as_utc
from app.spec07_ports import JsonObject


def history_at(cutoff: datetime, workspace: int, connector_ids: set[int] | None = None):
    ranking = select(
        ConnectorHistory.id,
        func.row_number()
        .over(
            partition_by=ConnectorHistory.connector_id,
            order_by=(ConnectorHistory.version.desc(), ConnectorHistory.id.desc()),
        )
        .label("rank"),
    ).where(
        ConnectorHistory.created_at <= as_utc(cutoff),
        ConnectorHistory.connector_id.in_(
            select(Connector.id).where(Connector.workspace_id == workspace)
        ),
    )
    if connector_ids is not None:
        ranking = ranking.where(ConnectorHistory.connector_id.in_(connector_ids))
    rows = ranking.subquery()
    return select(ConnectorHistory).join(rows, rows.c.id == ConnectorHistory.id).where(rows.c.rank == 1)


def replay_targets(
    db: Session, workspace: int, cutoff: datetime | None, ids: set[int],
) -> dict[int, ConnectorHistory]:
    if cutoff is None:
        return {}
    return {
        row.connector_id: row
        for row in db.scalars(history_at(cutoff, workspace, ids))
    }


def replay_snapshot(
    db: Session,
    workspace: int,
    cutoff: datetime | None,
    order: Order | None,
    steps: list[StepInput],
) -> JsonObject:
    if cutoff is None or order is None:
        missing: JsonObject = {
            "mode": "replay",
            "status": "missing",
            "message": "缺少指定时点的可核验原单或落仓证据",
        }
        if cutoff is not None:
            missing["as_of"] = as_utc(cutoff).isoformat()
        return missing
    cutoff = as_utc(cutoff)
    wanted = {(step.connector_id, step.connector_version) for step in steps}
    verified = {
        (row.connector_id, row.version)
        for row in db.scalars(history_at(cutoff, workspace, {step.connector_id for step in steps}))
        if row.status == "verified"
    }
    evidence: JsonObject = {
        "mode": "replay",
        "as_of": cutoff.isoformat(),
        "status": "evaluated",
        "facts": {
            "version": order.version,
            "batch_id": order.batch,
            "contract_no": order.contract,
            "amount": format(order.amount, "f"),
        },
    }
    if verified != wanted:
        return evidence | {"status": "missing", "message": "缺少该时点已核验的连接器版本"}
    covered = set(
        db.execute(
            select(Grant.connector_id, Grant.connector_version, Grant.action).where(
                Grant.workspace_id == workspace,
                Grant.object_type == "sales_order",
                tuple_(Grant.connector_id, Grant.connector_version).in_(wanted),
                Grant.created_at <= cutoff,
                Grant.expires_at > cutoff,
                Grant.max_amount >= order.amount,
                or_(Grant.revoked_at.is_(None), Grant.revoked_at > cutoff),
            )
        ).tuples()
    )
    evidence["threshold_covered"] = all(
        (step.connector_id, step.connector_version, step.action) in covered for step in steps
    )
    evidence["decision"] = "review"
    evidence["message"] = "已回放当时事实和额度。缺少可独立复核的历史岗位授权时按人工拍板处理。"
    return evidence


def shadow_snapshot(
    order: Order, keys: list[str], reason: str | None, observed_at: datetime
) -> JsonObject:
    return {
        "mode": "shadow",
        "status": "evaluated",
        "decision": "review" if reason else "eligible",
        "reason": reason,
        "observed_at": observed_at.isoformat(),
        "fact_version": order.version,
        "controlled_intent": stamp(["controlled", order.number, sorted(keys)]),
        "comparison": {"status": "pending"},
    }


def evaluation_view(db: Session, context: PermissionContext, run: Run) -> JsonObject | None:
    snapshot = db.scalar(
        select(RunEvent.snapshot)
        .where(
            RunEvent.run_id == run.id,
            RunEvent.event == "submitted",
        )
        .order_by(RunEvent.version)
        .limit(1)
    )
    evidence = snapshot.get("evaluation") if snapshot else None
    if not isinstance(evidence, dict):
        return None
    if run.mode != "shadow":
        return evidence
    intent, version = evidence.get("controlled_intent"), evidence.get("fact_version")
    if not isinstance(intent, str) or not isinstance(version, str):
        return evidence
    human = db.scalar(
        select(RunEvent)
        .join(Run, Run.id == RunEvent.run_id)
        .where(
            *action_scope(db, context),
            Run.intent == intent,
            Run.source_version == version,
            RunEvent.actor_id.is_not(None),
            RunEvent.event.in_(("approved", "rejected")),
        )
        .order_by(RunEvent.created_at.desc(), RunEvent.id.desc())
        .limit(1)
    )
    if human is not None:
        evaluation = dict(evidence)
        evaluation["comparison"] = {
            "status": "compared",
            "decision": human.event,
            "event_id": human.id,
            "run_id": human.run_id,
            "actor_id": human.actor_id,
            "decided_at": as_utc(human.created_at).isoformat(),
        }
        return evaluation
    return evidence
