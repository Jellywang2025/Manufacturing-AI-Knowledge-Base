"""Spec-07 外部动作返修的传输和授权反例。"""

from asyncio import Event, create_task, get_running_loop, run, wait_for
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event as ThreadEvent
from typing import cast

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import Table as SqlTable
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.policy import PermissionContext
from app.modules.external_actions import policy
from app.modules.external_actions.access import threaded_db
from app.modules.external_actions.evaluation import replay_snapshot
from app.modules.external_actions.models import (
    Connector,
    ConnectorHistory,
    Control,
    Grant,
    Run,
    Step,
)
from app.modules.external_actions.orders import Order
from app.modules.external_actions.runs import recoverable_steps
from app.modules.external_actions.schemas import StepInput, operation_name
from app.modules.external_actions.transport import Outbound, Target, invoke

KEY = "6212b4c5-c811-45cd-a34b-d0389202b933"
ACTION = Outbound("bitable_write", KEY, {"order_no": "SO-1", "amount": 1})
TABLE = {
    "app_id": "app",
    "base_id": "base",
    "table_id": "tbl",
    "datasource_id": 1,
    "fingerprint_field": "Origin",
    "external_key_field": "Key",
    "field_map": {"order_no": "Order", "amount": "Amount"},
}


def bitable_table(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/internal"):
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "synthetic-token"})
    assert request.url.path.endswith("/records/search")
    return httpx.Response(
        200,
        json={
            "code": 0,
            "data": {
                "has_more": False,
                "items": [
                    {
                        "record_id": "rec",
                        "last_modified_time": 1710000111000,
                        "fields": {
                            "Key": KEY,
                            "Origin": "source",
                            "Order": "SO-1",
                            "Amount": 1,
                            "Comment": "人工补录",
                        },
                    }
                ],
            },
        },
    )


def test_ac01_bitable_read_scope_does_not_grant_write():
    app = FastAPI()
    app.state.external_transport = httpx.MockTransport(bitable_table)
    assert (
        run(
            invoke(
                app,
                Target("feishu_bitable", TABLE, {"app_secret": "synthetic"}, "source"),
                "verify",
            )
        ).status
        != "succeeded"
    )


def test_ac01_lost_create_response_can_confirm_receipt_without_issuing_echo():
    app = FastAPI()
    app.state.external_transport = httpx.MockTransport(bitable_table)
    result = run(
        invoke(
            app,
            Target("feishu_bitable", TABLE, {"app_secret": "synthetic"}, "source"),
            "check",
            ACTION,
        )
    )
    assert result.status == "succeeded" and result.receipt == "rec"
    assert result.modified_at is None and result.fields is None


def test_ac01_only_scoped_bitable_authority_can_create_an_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "https://evidence.invalid")
    target = Target(
        "feishu_bitable",
        TABLE | {"evidence_url": "https://evidence.invalid"},
        {"app_secret": "synthetic", "evidence_token": "synthetic-evidence"},
        "source",
    )
    wrong_table = True
    sends = 0
    modification: object = 1710000111000

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        if request.url.host == "evidence.invalid":
            assert request.headers["Authorization"] == "Bearer synthetic-evidence"
            assert dict(request.url.params) == {
                "kind": "feishu_bitable",
                "operation": "bitable_write",
                "app_id": "app",
                "base_id": "base",
                "table_id": "tbl",
            }
            return httpx.Response(
                200,
                json={
                    "identity": {
                        "kind": "feishu_bitable",
                        "operation": "bitable_write",
                        "app_id": "app",
                        "base_id": "base",
                        "table_id": "other" if wrong_table else "tbl",
                    },
                    "field_map": {"order_no": "Order", "amount": "Amount"},
                    "can_read_receipt": True,
                    "can_write": True,
                    "unique_external_key": True,
                    "collaboration_only": True,
                    "external_key_field": "Key",
                    "fingerprint_field": "Origin",
                    "immutable_write_snapshot": True,
                },
            )
        if request.url.path.endswith("/records"):
            sends += 1
            assert request.url.params["client_token"] == KEY
            assert request.headers["Authorization"] == "Bearer synthetic-token"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "record": {
                            "record_id": "rec",
                            **({"last_modified_time": modification} if modification is not None else {}),
                            "fields": {
                                "Key": KEY,
                                "Origin": "source",
                                "Order": "SO-1",
                                "Amount": 1,
                            },
                        }
                    },
                },
            )
        return bitable_table(request)

    app = FastAPI()
    app.state.external_transport = httpx.MockTransport(handle)
    assert run(invoke(app, target, "verify")).status != "succeeded"
    assert run(invoke(app, target, "send", ACTION, before_send=lambda: None)).status != "succeeded"
    assert sends == 0
    wrong_table = False
    assert run(invoke(app, target, "verify")).status == "succeeded"
    creation = run(invoke(app, target, "send", ACTION, before_send=lambda: None))
    assert creation.status == "succeeded" and creation.modified_at == 1710000111000
    assert creation.fields == {"Key": KEY, "Order": "SO-1", "Amount": 1}
    assert sends == 1
    for modification in (None, "1710000111000", True, 0):
        creation = run(invoke(app, target, "send", ACTION, before_send=lambda: None))
        assert creation.status == "unknown" and creation.modified_at is None
        assert not creation.fields
    assert sends == 5


def test_ac01_final_identity_recheck_follows_target_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """以锁所在的调用间隙模拟撤权，正式等锁证明留给真实 PG。"""
    revoked = False
    proof = Order("SO-1", "HT-1", Decimal(1), 1, 1, None, None, "same")

    def recover_authority(*_args, **kwargs) -> PermissionContext:
        if revoked and kwargs.get("lock", True):
            raise HTTPException(403, "模拟等锁期间撤权")
        return cast(PermissionContext, object())

    def connector_locked(*_args):
        nonlocal revoked
        revoked = True
        return Target("feishu_bitable", TABLE, {}, "source"), 1

    monkeypatch.setattr(policy, "restore", recover_authority)
    monkeypatch.setattr(policy, "run_order", lambda *_args, **_kwargs: proof)
    monkeypatch.setattr(policy, "step_target", connector_locked)
    app = FastAPI()
    app.state.credential_cipher = object()
    action = Run(workspace_id=1, authority="staged", approval="staged", control_version=1)
    settings = Control(workspace_id=1, version=1, mode="controlled", halted=False)
    with Session() as db, pytest.raises(HTTPException, match="模拟等锁期间撤权"):
        policy.release_step(db, app, settings, action, Step())


def test_ac01_short_db_phase_does_not_block_other_async_requests() -> None:
    async def exercise() -> None:
        app = FastAPI()
        engine = create_engine("sqlite+pysqlite://")
        app.state.session_factory = sessionmaker(engine)
        app.state.sqlite_session_lock = None
        request = Request({"type": "http", "app": app})
        loop = get_running_loop()
        waiting = Event()
        unlocked = ThreadEvent()

        def simulated_lock(_db: Session) -> None:
            loop.call_soon_threadsafe(waiting.set)
            assert unlocked.wait(2)

        worker = create_task(threaded_db(request, simulated_lock))
        try:
            await wait_for(waiting.wait(), timeout=1)
            assert not worker.done()
            unlocked.set()
            await wait_for(worker, timeout=1)
        finally:
            unlocked.set()
            engine.dispose()

    run(exercise())


def test_ac01_recovery_refuses_pending_chain_after_unknown_result() -> None:
    action = Run(status="compensation", task_id=None)
    confirmed = Step(status="succeeded", receipt_no="posted")
    failed = Step(status="failed", receipt_no=None, dispatch_until=None)
    assert recoverable_steps(action, [confirmed, failed]) == [failed]
    failed.status = "unknown"
    assert recoverable_steps(action, [confirmed, failed]) == []


def test_ac01_business_operation_aliases_share_vendor_deduplication_key() -> None:
    assert operation_name("wecom_card") == operation_name("wecom_todo")
    assert (
        operation_name("openapi_notify")
        == operation_name("webhook_notify")
        == operation_name("kingdee_notice")
    )
    assert operation_name("dingtalk_card") != operation_name("dingtalk_todo")


def test_ac01_replay_only_applies_threshold_evidence_before_cutoff() -> None:
    cutoff = datetime(2026, 12, 11, tzinfo=UTC)
    engine = create_engine("sqlite+pysqlite://")
    cast(SqlTable, Connector.__table__).create(engine)
    cast(SqlTable, ConnectorHistory.__table__).create(engine)
    cast(SqlTable, Grant.__table__).create(engine)
    try:
        with Session(engine) as db:
            db.add(Connector(
                id=1, workspace_id=1, version=2, kind="feishu_bitable", code="history",
                name="历史连接器", settings={}, credentials="synthetic", enabled=False, verified=False,
            ))
            db.add(
                ConnectorHistory(
                    connector_id=1,
                    version=1,
                    status="verified",
                    snapshot={},
                    created_at=cutoff - timedelta(days=1),
                )
            )
            db.add(
                Grant(
                    workspace_id=1,
                    connector_id=1,
                    connector_version=1,
                    object_type="sales_order",
                    action="bitable_write",
                    max_amount=Decimal(99),
                    expires_at=cutoff + timedelta(days=2),
                    created_at=cutoff + timedelta(days=1),
                    actor_id=1,
                    authority="test",
                )
            )
            snapshot = Order("SO-1", "HT-1", Decimal(12), 1, 1, None, None, "historical")
            step = StepInput(connector_id=1, connector_version=1, action="bitable_write")
            result = replay_snapshot(db, 1, cutoff, snapshot, [step])
            assert result["facts"] == {
                "version": "historical",
                "amount": "12",
                "batch_id": 1,
                "contract_no": "HT-1",
            }
            assert result["threshold_covered"] is False
            assert replay_snapshot(db, 1, cutoff, None, [step])["status"] == "missing"
            db.add(ConnectorHistory(
                connector_id=1,
                version=2,
                status="disabled",
                snapshot={},
                created_at=cutoff + timedelta(hours=1),
            ))
            assert replay_snapshot(db, 1, cutoff, snapshot, [step])["status"] == "evaluated"
            assert replay_snapshot(
                db, 1, cutoff + timedelta(hours=2), snapshot, [step]
            )["status"] == "missing"
    finally:
        engine.dispose()
