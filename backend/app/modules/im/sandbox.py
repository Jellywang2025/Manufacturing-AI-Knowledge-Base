from collections.abc import Mapping
from datetime import date

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.im.organization import history
from app.modules.system.models import User


def stage(
    db: Session,
    context: PermissionContext,
    today: date,
    users: Mapping[str, User],
    batches: Mapping[str, int],
) -> None:
    history(
        db,
        context.selected_workspace(),
        context.user_id,
        "sandbox",
        "华兴办公平台联调",
        "awaiting_config",
        {
            "business_date": today.isoformat(),
            "recipient_id": users["chair"].id,
            "source_batches": {
                "contracts": batches["hx_contracts"],
                "sales_orders": batches["hx_sales_orders"],
            },
            "inbox_path": "/business/inbox",
            "setup_path": "/system/im",
        },
    )
