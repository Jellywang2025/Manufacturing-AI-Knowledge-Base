from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_credential_condition
from app.modules.im.models import ImHistory

_KINDS = ("provider", "sync", "binding", "delivery", "receipt", "replay", "sandbox")
HISTORY_DETAILS = {f"im_{kind}": "/im/history/{id}" for kind in _KINDS}


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any]
) -> None:
    if not context.is_fde_admin or not include("business", "fde"):
        return
    for kind in _KINDS:
        query = select(ImHistory).where(
            ImHistory.workspace_id == context.selected_workspace(),
            ImHistory.kind == kind,
            current_web_credential_condition(context),
        )
        add(
            "business",
            f"im_{kind}",
            query,
            ImHistory.id,
            ImHistory.created_at,
            ImHistory.title,
            ImHistory.status,
            actor=ImHistory.actor_id,
            permission="fde",
        )
