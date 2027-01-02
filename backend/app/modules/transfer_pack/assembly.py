from fastapi import APIRouter, FastAPI

from app.modules.transfer_pack.router import router
from app.modules.transfer_pack.schemas import PERMISSION
from app.modules.transfer_pack.service import ACTIONS

ROUTERS: tuple[APIRouter, ...] = (router,)
PERMISSIONS = {PERMISSION: "管理单厂脱敏迁厂"}
AUDIT_ACTIONS = ACTIONS


def install(app: FastAPI) -> None:
    # HTTP 入口在请求内读取父组装完成的外部动作定义端口。
    return None
