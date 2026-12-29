from fastapi import FastAPI

from app.modules.im.callbacks import router as callbacks_router
from app.modules.im.delivery import Delivery
from app.modules.im.oauth import router as oauth_router
from app.modules.im.provider import protect_vendor_logs
from app.modules.im.receipts import refresh_decided
from app.modules.im.replay import router as replay_router
from app.modules.im.router import router as directory_router

ROUTERS = (directory_router, oauth_router, callbacks_router, replay_router)
PERMISSIONS: dict[str, str] = {}
AUDIT_ACTIONS = {
    "im.provider.configure": "更新办公平台配置",
    "im.provider.disable": "停用办公平台",
    "im.directory.sync": "同步办公平台通讯录",
    "im.binding.activate": "激活办公平台员工绑定",
    "im.binding.disable": "停用办公平台员工绑定",
    "im.oauth.login": "使用办公平台单点登录",
}


def install(app: FastAPI) -> None:
    protect_vendor_logs()
    app.state.im = Delivery(app, refresh_decided)
