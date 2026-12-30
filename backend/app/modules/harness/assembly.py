"""注册 Harness 公开端口和当前会话工厂的事务观察。"""

from logging import getLogger

from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from app.infra.worker_queue import utc_now
from app.modules.harness import source_events
from app.modules.harness.events import PgEventBus
from app.modules.harness.router import router
from app.modules.harness.service import DECIDE, DENIALS, DENIED, READ, Decisions
from app.modules.harness.transports import configured_transport
from app.modules.system.audit import audit

ROUTERS = (router,)
PERMISSIONS = {READ: "查看获授权的人工拍板提案", DECIDE: "处置获授权的人工拍板提案"}
AUDIT_ACTIONS = {
    "harness.decision.approve": "批准业务提案",
    "harness.decision.reject": "驳回业务提案并重算",
    "harness.decision.exception": "批准本单特批",
    "harness.decision.transfer": "转交业务提案",
    "harness.decision.snooze": "暂缓业务提案",
    "harness.followup.complete": "完成业务提案跟进",
    "harness.followup.reassign": "重派业务提案跟进",
    "ontology.ruling.confirm.denied": "拦截已确认的旧口径裁决待办",
    "ontology.metric.confirm.denied": "拦截已确认的旧指标裁决待办",
    DENIED: "拦截业务提案处置",
}
logger = getLogger(__name__)


def install(app: FastAPI) -> None:
    factory: sessionmaker[Session] = app.state.session_factory
    bus = PgEventBus()
    app.state.harness_transport = configured_transport()
    app.state.harness_clock = utc_now
    app.state.harness = Decisions(app, bus)
    app.state.stop_sources = {}
    app.state.stops = app.state.harness
    factory.configure(info={
        **(factory.kw.get("info") or {}),
        "spec07_stops": app.state.stops, "stop_sources": app.state.stop_sources,
    })
    source_events.install(factory, bus, app.state.harness.clock)

    def denied(db: Session, transaction: SessionTransaction) -> None:
        if transaction.parent is not None:
            return
        failures = db.info.pop(DENIALS, [])
        if failures:
            try:
                with factory.begin() as ledger:
                    for actor, workspace, target in failures:
                        audit(ledger, actor, workspace, DENIED, target)
            except SQLAlchemyError as error:
                logger.error("拍板拒绝审计暂不可用 %s", type(error).__name__)

    event.listen(factory, "after_transaction_end", denied)
