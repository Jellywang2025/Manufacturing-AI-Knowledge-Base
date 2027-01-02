from fastapi import FastAPI

from app.modules.exploration.assets import router as assets_router
from app.modules.exploration.authority import ASSET_CREATED, ASSET_UPDATED, DENIED
from app.modules.exploration.monitor import AUDIT_ACTION as MONITOR_RUN
from app.modules.exploration.monitor import AUDIT_DENIED as MONITOR_DENIED
from app.modules.exploration.orders import DRAFT_CREATED, AssistantStopSource
from app.modules.exploration.planning import DRAFT, READ, SAVE
from app.modules.exploration.router import router
from app.modules.exploration.service import Exploration
from app.modules.exploration.source_review import CONFIRMED

ROUTERS = (router, assets_router)
PERMISSIONS = {
    READ: "在授权范围内进行经营查证",
    DRAFT: "起草需要人工拍板的 STOP 提案",
    SAVE: "保存已授权的查证路径",
}
AUDIT_ACTIONS = {
    CONFIRMED: "人工确认合同凭证原文",
    DRAFT_CREATED: "创建待人工处理的经营提案",
    DENIED: "拒绝经营查证写入",
    ASSET_CREATED: "保存经营查证路径",
    ASSET_UPDATED: "修改经营监控卡片",
    MONITOR_RUN: "定期重查经营监控卡片",
    MONITOR_DENIED: "经营监控需要重新授权",
}


def install(app: FastAPI) -> None:
    app.state.exploration = Exploration(app)
    app.state.stop_sources["assistant"] = AssistantStopSource()
