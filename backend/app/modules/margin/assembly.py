from fastapi import APIRouter, FastAPI

from app.modules.margin.query import Margin
from app.modules.margin.router import router
from app.modules.margin.schemas import DECIDE, READ, WRITE
from app.modules.margin.service import ACTIONS, MarginStopSource
from app.spec07_ports import MarginPort

ROUTERS: tuple[APIRouter, ...] = (router,)
PERMISSIONS = {READ: "查看订单毛利", WRITE: "补录订单毛利依据", DECIDE: "裁决毛利口径及处置红线"}
AUDIT_ACTIONS = ACTIONS


def install(app: FastAPI) -> None:
    service: MarginPort = Margin()
    app.state.margin = service
    app.state.stop_sources["margin"] = MarginStopSource()
