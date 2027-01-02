"""在全站历史先应用本空间、当前岗位与原单行域。"""

from collections.abc import Callable, Collection
from typing import Any

from sqlalchemy import case, literal, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.external_actions.access import READ
from app.modules.external_actions.ledger_read import LedgerScope
from app.modules.external_actions.models import (
    Connector,
    ConnectorHistory,
    ControlHistory,
    Run,
    RunEvent,
    Step,
)

RUN_KINDS = ("external_run", "external_run_event")


def verify_event_steps(db: Session, workspace: int, events: Collection[RunEvent]) -> None:
    """旧档可能按动作号单键收集步骤。只读核对已授权页，保留历史状态和原档。"""
    if not events:
        return
    run_ids = {event.run_id for event in events}
    rows = db.execute(
        select(Step.run_id, Step.id, Step.external_no, Step.receipt_no)
        .where(Step.workspace_id == workspace, Step.run_id.in_(run_ids))
    )
    owned = {(row.run_id, row.id): row for row in rows}
    for event in events:
        snapshot = event.snapshot
        if not isinstance(snapshot, dict) or snapshot.get("id", event.run_id) != event.run_id:
            raise ValueError("历史记录与动作不符")
        if event.step_id is not None and (event.run_id, event.step_id) not in owned:
            raise ValueError("事件步骤归属不明")
        # 历史摘要允许没有步骤；有步骤时必须逐项证明，不截断后伪装成完整快照。
        steps = snapshot.get("steps", [])
        if not isinstance(steps, list):
            raise TypeError("历史步骤记录异常")
        for step in steps:
            if not isinstance(step, dict) or type(step.get("id")) is not int:
                raise ValueError("历史步骤标识不明")
            actual = owned.get((event.run_id, step["id"]))
            if (actual is None or step.get("external_no") != actual.external_no
                    or step.get("receipt_no") not in (None, actual.receipt_no)):
                raise ValueError("历史步骤与回执归属不明")


def verify_event_page(db: Session, workspace: int, event_ids: set[int]) -> None:
    if not event_ids:
        return
    events = db.scalars(
        select(RunEvent).join(Run).where(Run.workspace_id == workspace, RunEvent.id.in_(event_ids))
    ).all()
    if len(events) != len(event_ids):
        raise ValueError("动作历史页归属不明")
    verify_event_steps(db, workspace, events)

HISTORY_DETAILS = {
    "external_run": "/external-actions/runs/{id}",
    "external_run_event": "/external-actions/runs/{parent_id}/history/{id}",
    "external_connector": "/external-actions/connectors/{parent_id}/history/{id}",
    "external_control": "/external-actions/control/history/{id}",
}


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any]
) -> None:
    if not include("business", READ):
        return
    control_status = case((ControlHistory.after["halted"].as_boolean(), "halted"), else_="released")
    add(
        "business",
        "external_control",
        select(ControlHistory).where(
            ControlHistory.workspace_id == context.selected_workspace(),
            current_web_operation_condition(context, READ),
        ),
        ControlHistory.id,
        ControlHistory.created_at,
        literal("放权与熔断"),
        control_status,
        actor=ControlHistory.actor_id,
        permission=READ,
    )
    if context.is_fde_admin:
        add(
            "business",
            "external_connector",
            select(ConnectorHistory)
            .join(Connector)
            .where(
                Connector.workspace_id == context.selected_workspace(),
            ),
            ConnectorHistory.version,
            ConnectorHistory.created_at,
            Connector.code,
            ConnectorHistory.status,
            actor=ConnectorHistory.actor_id,
            parent=ConnectorHistory.connector_id,
            permission=READ,
        )


def add_runs(scope: LedgerScope, add: Callable[..., Any]) -> None:
    permitted = scope.conditions
    add(
        "business",
        "external_run",
        select(Run).where(*permitted),
        Run.id,
        Run.created_at,
        Run.order_no,
        Run.status,
        actor=Run.operator_id,
        permission=READ,
        extra_text=(Run.contract_no,),
    )
    add(
        "business",
        "external_run_event",
        select(RunEvent).join(Run, Run.id == RunEvent.run_id).where(*permitted),
        RunEvent.id,
        RunEvent.created_at,
        Run.order_no,
        RunEvent.status,
        actor=RunEvent.actor_id,
        parent=RunEvent.run_id,
        permission=READ,
        extra_text=(Run.contract_no,),
    )
