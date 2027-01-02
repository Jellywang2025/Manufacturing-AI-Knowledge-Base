"""S1 公开 HTTP、独立 PG 队列与外部回环的实现自测。

独立工作树可装配本片。需要 STOP 的流程只走父会话的真实 Harness 联验。
"""

from collections.abc import Callable
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, literal, select

from app import main
from app.core.policy import background_web_context
from app.infra.raw_warehouse import RawWorkspace, workspace_namespace
from app.infra.worker_queue import Queue, utc_now
from app.modules.external_actions import assembly, worker
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.stops import ExternalStops
from app.modules.ingestion.models import IngestionBatch
from app.modules.sandbox import service as sandbox
from tests.test_spec07_actions_protected_http import (
    DRAFT,
    QUERY,
    RECORDS,
    ROOT,
    Case,
    accepted,
    case,
    compensate,
    connector,
    control,
    grants,
    simultaneous,
    step,
    target,
    verify,
    verify_path,
)
from tests.test_system_contract import API, AUDIT_LOGS, JsonObject, assert_status

# 复用独立测试官的实际回环目标与华兴 API 准备。保护文件保持原样。
__all__ = ["case", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]
ROLE_PERMISSIONS = {
    "chair": ("external:read", "external:approve", "external:submit", "external:breaker"),
    "finance-director": ("external:read", "external:approve", "external:submit"),
    "finance-clerk": ("external:read", "external:reconcile"),
}


@pytest.fixture(autouse=True)
def install_when_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "https://evidence.invalid")
    original: Callable[..., FastAPI] = main.create_app

    def create(*args, **kwargs) -> FastAPI:
        options = dict(kwargs)
        options["module_permissions"] = (
            dict(options.get("module_permissions") or {}) | assembly.PERMISSIONS
        )
        app = original(*args, **options)
        if getattr(app.state, "external_actions", None) is not None:
            return app
        for role, additions in ROLE_PERMISSIONS.items():
            name, group, scope, permissions = sandbox.ROLES[role]
            monkeypatch.setitem(
                sandbox.ROLES, role, (name, group, scope, (*permissions, *additions))
            )
        app.state.stop_sources = {}
        assembly.install(app)
        for router in assembly.ROUTERS:
            app.include_router(router, prefix="/api/v1")
        return app

    monkeypatch.setattr(main, "create_app", create)


def configured(case: Case) -> tuple[int, list[JsonObject]]:
    """开发夹具显式提供独立写权限证据，保护契约的只读响应保持原样。"""
    source = accepted(
        case.client.post(
            f"{API}/ingestion/datasources",
            headers=case.fde,
            json={
                "db_type": "feishu_bitable",
                "name": "同案飞书增量",
                "source_system": "合成飞书",
                "connection_uri": "feishu://cli_red60/base_red60/tbl_red60",
                "password": "synthetic-feishu-secret",
                "connector_config": {
                    "modified_field": "更新时间",
                    "fingerprint_field": "origin",
                    "source_fingerprint": "local-a",
                },
            },
        ),
        201,
    )
    source_id = int(source["datasource_id"])
    previous = case.app.state.external_transport

    class Evidence(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host != "evidence.invalid":
                return await previous.handle_async_request(request)
            assert request.method == "GET" and request.url.path == "/makb/capabilities"
            assert request.headers["Authorization"] == "Bearer synthetic-evidence"
            assert dict(request.url.params) == {
                "kind": "feishu_bitable",
                "operation": "bitable_write",
                "app_id": "cli_red60",
                "base_id": "base_red60",
                "table_id": "tbl_red60",
            }
            return httpx.Response(
                200,
                json={
                    "identity": dict(request.url.params),
                    "can_read_receipt": True,
                    "can_write": True,
                    "collaboration_only": True,
                    "unique_external_key": True,
                    "immutable_write_snapshot": True,
                    "external_key_field": "external_no",
                    "fingerprint_field": "origin",
                    "field_map": {"order_no": "order_no", "amount": "amount"},
                },
            )

    case.app.state.external_transport = Evidence()
    bitable = accepted(
        case.client.post(
            f"{ROOT}/connectors",
            headers=case.fde,
            json={
                "code": "feishu_bitable",
                "name": "飞书多维表格",
                "kind": "feishu_bitable",
                "settings": {
                    "app_id": "cli_red60",
                    "base_id": "base_red60",
                    "table_id": "tbl_red60",
                    "datasource_id": source_id,
                    "external_key_field": "external_no",
                    "fingerprint_field": "origin",
                    "field_map": {"order_no": "order_no", "amount": "amount"},
                    "evidence_url": "https://evidence.invalid",
                },
                "credentials": {
                    "app_secret": "synthetic-feishu-secret",
                    "evidence_token": "synthetic-evidence",
                },
            },
        ),
        201,
    )
    feishu = verify(case, bitable)
    kingdee = verify(case, connector(case, "kingdee"))
    assert case.target.writes() == []
    return source_id, [step(feishu, "bitable_write"), step(kingdee, "kingdee_draft")]


def consume(case: Case) -> None:
    queue = Queue(case.app.state.session_factory, lease_seconds=30)
    claim = queue.claim(kinds=(worker.TASK_KIND,))
    assert claim is not None
    worker.execute(case.app, queue, claim)


def test_ac01_m6_versions_echo_and_precise_unknown_reconciliation(case: Case) -> None:
    source, steps = configured(case)
    chair, finance = case.login("老板"), case.login("财务专员")
    control(case, chair, "controlled")
    grants(case, chair, steps)
    request = accepted(case.submit(chair, "s1-timeout", steps), 202)
    assert request["status"] == "queued"
    case.target.slow_draft = True
    consume(case)
    assert case.target.draft_cancelled.wait(1)
    assert case.target.disconnected is not None and case.target.draft_started is not None
    assert 0 < case.target.disconnected - case.target.draft_started <= 10
    pending = case.read(request["id"], finance)
    assert pending["status"] == "compensation"
    assert pending["steps"][0]["receipt_no"] == "rec_red60"
    assert pending["steps"][1]["owner_id"] == case.accounts["财务专员"]["user_id"]
    assert pending["steps"][1]["status"] == "unknown"
    with case.app.state.session_factory() as db:
        actions = cast(assembly.ExternalActions, case.app.state.external_actions)
        assert actions.bound(db, case.site, source, 1)
        assert not actions.bound(db, case.foreign, source, 1)
        (echo,) = actions.echoes(db, case.site, source, 1, {"rec_red60"})
        assert echo.fields["amount"] == 300000
        assert type(echo.fields["amount"]) is int
        assert "origin" not in echo.fields and echo.fingerprint == "local-a"
        assert actions.echoes(db, case.foreign, source, 1, {"rec_red60"}) == []

    case.target.query_results.append("empty")
    accepted(compensate(case, finance, pending, "retry"), 200)
    assert len(case.target.writes()) == 2
    current = case.read(request["id"], finance)
    results = simultaneous(
        lambda: compensate(case, finance, current),
        lambda: compensate(case, finance, current),
    )
    assert sorted(item.status_code for item in results) == [200, 409]
    settled = case.read(request["id"], finance)
    assert settled["status"] == "completed"
    assert settled["steps"][0] == pending["steps"][0]
    assert settled["steps"][1]["receipt_no"] == "TMP-KD-RED60"
    history = accepted(
        case.client.get(f"{ROOT}/runs/{request['id']}/history", headers=finance), 200
    )
    assert history["total"] >= 7
    assert history["items"][0]["event"] == "reconciled"
    assert len(case.target.writes()) == 2


@pytest.mark.parametrize("conflict", [False, True])
def test_ac01_known_no_send_can_retry_one_step_only(
    case: Case, monkeypatch: pytest.MonkeyPatch, conflict: bool,
) -> None:
    _, steps = configured(case)
    chair, finance = case.login("老板"), case.login("财务专员")
    control(case, chair, "controlled")
    grants(case, chair, steps)
    row = accepted(case.submit(chair, "s1-no-connect", steps), 202)
    previous = case.app.state.external_transport
    attempts = 0
    checked: list[int] = []

    class FailFirstDraft(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            if request.url.path.endswith(DRAFT):
                attempts += 1
                if attempts == 1:
                    raise httpx.ConnectError("合成连接失败", request=request)
            response = await previous.handle_async_request(request)
            if request.url.path.endswith(QUERY):
                checked.append(response.status_code)
            return response

    monkeypatch.setattr(case.app.state, "external_transport", FailFirstDraft())
    consume(case)
    pending = case.read(row["id"], finance)
    assert pending["steps"][1]["status"] == "failed"
    assert case.target.writes() == [RECORDS]
    if conflict:
        checked.clear()
        engine = case.app.state.database_engine
        observed: list[str] = []
        with engine.connect() as writer:
            def occupy(conn, cursor, statement, *_args):
                if (checked and not observed and "raw_sales_orders" in statement
                        and "IN SHARE MODE NOWAIT" in statement):
                    observed.append("locked")
                    writer.exec_driver_sql(
                        f'LOCK TABLE "{workspace_namespace(case.site)}".raw_sales_orders IN ROW EXCLUSIVE MODE NOWAIT'
                    )

            def release(error):
                if observed == ["locked"] and getattr(error.original_exception, "sqlstate", None) == "55P03":
                    writer.rollback()
                    observed.append("released")

            event.listen(engine, "before_cursor_execute", occupy)
            event.listen(engine, "handle_error", release)
            try:
                response = compensate(case, finance, pending, "retry")
            finally:
                event.remove(engine, "before_cursor_execute", occupy)
                event.remove(engine, "handle_error", release)
        audit = case.client.get(AUDIT_LOGS, headers=case.fde, params={"action": "external.ledger.unavailable"})
        print(f"query={checked} conflict={observed} reconcile={response.status_code} audits={len(audit.json())}")
        assert checked == [200] and observed == ["locked", "released"]
        assert attempts == 1 and case.target.writes() == [RECORDS]
        assert response.status_code == 503 and response.json() == {"detail": "暂时无法读取落仓台账，请稍后重试"}
        assert audit.status_code == 200 and len(audit.json()) == 1 and audit.json()[0]["resource_id"] is None
        with case.app.state.session_factory() as db:
            assert db.get_one(Step, pending["steps"][1]["id"]).dispatch_until is None
        pending = case.read(row["id"], finance)
        assert pending["steps"][1]["status"] == "failed"
    settled = accepted(compensate(case, finance, pending, "retry"), 200)
    assert settled["status"] == "completed"
    assert settled["steps"][0] == pending["steps"][0]
    assert len(case.target.writes()) == 2 and len(case.target.drafts) == 1


def test_ac01_connector_lifecycle_stale_version_and_tier_two_never_verify(case: Case) -> None:
    configured_row = connector(case, "kingdee")
    current = verify(case, configured_row)
    detail = accepted(case.client.get(f"{ROOT}/connectors/{current['id']}", headers=case.fde), 200)
    assert "credentials" not in detail
    assert_status(
        case.client.post(verify_path(current), headers=case.fde, json={"version": 1}), 409
    )
    change = accepted(
        case.client.put(
            f"{ROOT}/connectors/{current['id']}",
            headers=case.fde,
            json={
                "version": current["version"],
                "name": "财务专用草稿",
                "settings": detail["settings"],
            },
        ),
        200,
    )
    assert change["enabled"] is change["verified"] is False
    newer = verify(case, change)
    stopped = accepted(
        case.client.post(
            f"{ROOT}/connectors/{current['id']}/disable",
            headers=case.fde,
            json={
                "version": newer["version"],
            },
        ),
        200,
    )
    assert not stopped["enabled"]
    path = f"{ROOT}/connectors/{current['id']}/history"
    history = accepted(case.client.get(path, headers=case.fde, params={"status": "edited"}), 200)
    (item,) = history["items"]
    assert item["snapshot"]["name"] == "财务专用草稿"
    diff = accepted(case.client.get(f"{path}/{item['version']}", headers=case.fde), 200)
    assert diff["before"]["name"] == "kingdee"
    assert "credentials" not in diff["snapshot"]

    tier_two = accepted(
        case.client.post(
            f"{ROOT}/connectors",
            headers=case.fde,
            json={
                "code": "yonyou-demo",
                "name": "用友模板",
                "kind": "yonyou",
                "settings": {"field_map": {"order_no": "销售单", "amount": "金额"}},
                "credentials": {},
            },
        ),
        201,
    )
    bound = accepted(
        case.client.post(
            f"{ROOT}/connectors/{tier_two['id']}/bind",
            headers=case.fde,
            json={
                "version": tier_two["version"],
            },
        ),
        200,
    )
    assert bound["verified"] is bound["enabled"] is False
    assert_status(
        case.client.post(verify_path(bound), headers=case.fde, json={"version": bound["version"]}),
        409,
    )
    assert case.target.writes() == []


def test_ac01_real_pg_token_and_intent_deduplicate_single_and_multi_step(case: Case) -> None:
    _, steps = configured(case)
    chair, second = case.login("老板"), case.login("老板")
    control(case, chair, "controlled")
    grants(case, chair, steps)
    pair = simultaneous(
        lambda: case.submit(chair, "s1-key-a", steps),
        lambda: case.submit(second, "s1-key-b", steps[:1]),
    )
    assert sorted(result.status_code for result in pair) == [202, 409]
    (winner,) = (result.json() for result in pair if result.status_code == 202)
    assert_status(case.submit(chair, "s1-third", steps), 409)
    consume(case)
    assert case.read(winner["id"], chair)["status"] == "completed"
    assert len(case.target.writes()) == len(winner["steps"])
    case.no_dispatch()


def test_ac01_stop_visibility_denies_current_duplicate_original_before_count(case: Case) -> None:
    _, steps = configured(case)
    chair = case.login("老板")
    original = accepted(case.submit(chair, "s1-stop-visibility", steps), 202)
    source = cast(ExternalStops, case.app.state.stop_sources["external"])
    chair_id = case.accounts["老板"]["user_id"]
    with case.app.state.session_factory.begin() as db:
        run = db.get_one(Run, original["id"])
        run.status = "stop"
        token = str(run.id)
        context = background_web_context(db, case.site, chair_id)
        assert db.scalar(select(1).where(source.visible(context, literal(token)))) is None
        assert db.scalar(select(1).where(source.visible(context, literal(token), db=db))) == 1
        assert source.load(db, context, token, lock=True) is not None
        prior = db.get_one(IngestionBatch, run.source_batch)
        batch = IngestionBatch(
            workspace_id=case.site,
            target_table=prior.target_table,
            source_system=prior.source_system,
            sheet_name=prior.sheet_name,
            status="completed",
            row_count=1,
        )
        db.add(batch)
        db.flush()
        warehouse = RawWorkspace(db.connection(), case.site)
        columns = tuple(warehouse.columns(prior.target_table))
        values = {
            "sales_order_no": run.order_no,
            "contract_no": run.contract_no,
            "order_quantity": "1",
            "order_amount": str(run.amount),
            "owner_user_id": str(case.accounts["销售专员"]["user_id"]),
        }
        warehouse.land(
            prior.target_table,
            columns,
            batch.id,
            prior.source_system,
            utc_now(),
            [
                (tuple(values.get(column) for column in columns), run.order_no),
            ],
        )
        assert db.scalar(select(1).where(source.visible(context, literal(token), db=db))) is None
        assert source.load(db, context, token, lock=True) is None
