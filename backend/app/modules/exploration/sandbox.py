from collections.abc import Mapping
from datetime import date

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.system.models import User


def stage(db: Session, context: PermissionContext, today: date, users: Mapping[str, User], batches: Mapping[str, int]) -> None:
    """复用正式华兴订单和资料。查证资产与草稿由演示用户显式保存。"""
