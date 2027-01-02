from collections.abc import Mapping
from datetime import date

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.system.models import User


def stage(
    db: Session, context: PermissionContext, today: date, users: Mapping[str, User],
    batches: Mapping[str, int],
) -> None:
    # 迁厂历史仅由 FDE 显式办理产生，沙箱沿用既有配置和里程碑。
    return None
