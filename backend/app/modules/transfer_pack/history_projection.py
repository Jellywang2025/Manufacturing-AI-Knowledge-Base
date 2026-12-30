from collections.abc import Callable
from typing import Any

from sqlalchemy import case, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.transfer_pack.models import Transfer
from app.modules.transfer_pack.schemas import PERMISSION

HISTORY_DETAILS = {"transfer_record": "/transfer-pack/history/{id}"}


def title():
    return case((Transfer.kind == "export", "导出脱敏配置包"), else_="导入脱敏配置包")


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if context.is_fde_admin and include("business", PERMISSION):
        query = select(Transfer).where(Transfer.workspace_id == context.selected_workspace())
        add("business", "transfer_record", query, Transfer.id, Transfer.created_at,
            title(), Transfer.status, actor=Transfer.actor_id, permission=PERMISSION)
