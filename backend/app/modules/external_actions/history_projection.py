"""在全站历史先应用本空间、当前岗位与原单行域。"""

from collections.abc import Callable
from typing import Any

from sqlalchemy import case, literal, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.external_actions.access import READ
from app.modules.external_actions.models import (
    Connector,
    ConnectorHistory,
    ControlHistory,
    Run,
    RunEvent,
)
from app.modules.external_actions.orders import action_scope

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
    permitted = action_scope(db, context)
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
