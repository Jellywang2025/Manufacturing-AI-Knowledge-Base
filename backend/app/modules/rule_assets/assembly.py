from fastapi import APIRouter, FastAPI

from app.decision_ports import RuleAssetsPort
from app.modules.rule_assets.access import PERMISSIONS as ASSET_PERMISSIONS
from app.modules.rule_assets.lifecycle import ACTIONS
from app.modules.rule_assets.router import router
from app.modules.rule_assets.service import RuleAssets

ROUTERS: tuple[APIRouter, ...] = (router,)
PERMISSIONS: dict[str, str] = ASSET_PERMISSIONS
AUDIT_ACTIONS: dict[str, str] = ACTIONS


def install(app: FastAPI) -> None:
    service: RuleAssetsPort = RuleAssets()
    app.state.rule_assets = service
