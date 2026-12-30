"""华兴受控演示从回放档和本地绑定模板开始。"""

from collections.abc import Mapping
from datetime import date

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.external_actions.models import Connector, ConnectorHistory, Control
from app.modules.system.models import User


def stage(
    db: Session,
    context: PermissionContext,
    today: date,
    users: Mapping[str, User],
    batches: Mapping[str, int],
) -> None:
    workspace = context.selected_workspace()
    db.add(Control(workspace_id=workspace, version=1, mode="replay", halted=False))
    settings = {
        "field_map": {"order_no": "销售订单号", "amount": "订单金额", "contract_no": "对应合同号"}
    }
    row = Connector(
        workspace_id=workspace,
        code="hx-yonyou-preview",
        name="用友销售单字段预览",
        kind="yonyou",
        version=1,
        settings=settings,
        credentials="",
        enabled=False,
        verified=False,
    )
    db.add(row)
    db.flush()
    db.add(
        ConnectorHistory(
            connector_id=row.id,
            version=1,
            status="bound",
            actor_id=context.user_id,
            snapshot={
                "id": row.id,
                "code": row.code,
                "name": row.name,
                "kind": row.kind,
                "version": 1,
                "settings": settings,
                "enabled": False,
                "verified": False,
            },
        )
    )
