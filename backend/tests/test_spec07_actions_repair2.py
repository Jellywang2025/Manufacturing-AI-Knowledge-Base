"""在真实 SQLite 业务表与 HTTP 入口复验来源、回放和 M6。共享身份端口用替身。"""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from json import dumps, loads
from pathlib import Path
from shutil import copyfile

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, literal, select, true
from sqlalchemy.orm import Session, sessionmaker

from app.core.crypto import CredentialCipher
from app.core.policy import PermissionContext, get_web_context
from app.infra.raw_warehouse import RawWorkspace
from app.infra.worker_queue import utc_now
from app.modules.external_actions import access, connectors, policy, reconcile, runs, state, stops
from app.modules.external_actions.connector_service import target_identity
from app.modules.external_actions.models import (
    Connector,
    ConnectorHistory,
    Control,
    ControlHistory,
    Grant,
    Run,
    Step,
)
from app.modules.external_actions.orders import find_order, order_scope
from app.modules.external_actions.transport import Target
from app.modules.external_actions.versions import stamp
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import AuditLog, DataScope
from app.spec07_ports import Recheck, StopRef
from app.web_authority import WebAuthority

ROOT = "/external-actions"
KEY = "01eebbf4-1c7f-462c-bc4e-f047201abe52"
ORDER = "SALE-2026-05"
FIELDS = ("sales_order_no", "contract_no", "order_amount", "department_id", "owner_user_id")
SETTINGS = {
    "base_url": "https://evidence.invalid",
    "target_id": "sales",
    "field_map": {"order_no": "order", "contract_no": "contract", "amount": "amount"},
}
IDENTITY = {"kind": "webhook", "operation": "gateway_notify", "target_id": "sales"}


def operator(department: int) -> PermissionContext:
    return PermissionContext(
        workspace_id=1, user_id=department, is_fde_admin=False, role_ids=(department,),
        dept_id=department, dept_descendants=frozenset(), data_scope=DataScope.DEPT_ONLY,
        permissions=frozenset({access.READ, access.SUBMIT, access.APPROVE, access.RECONCILE, access.BREAKER}),
        allowed_dept_ids=frozenset({department}), include_self=False, credential_type="web",
        web_auth_version=1,
    )


def land(db: Session, table: str, department: int, when: datetime, *, partial: bool = False) -> dict:
    columns = ("sales_order_no", "department_id") if partial else FIELDS
    values = (ORDER, str(department)) if partial else (ORDER, "HT-61", "820.5", str(department), str(department))
    batch = IngestionBatch(
        workspace_id=1, source_system="fixture", target_table=table, status="completed",
        row_count=1, created_at=when,
    )
    db.add(batch)
    db.flush()
    RawWorkspace(db.connection(), 1).land(table, columns, batch.id, "fixture", when, [(values, ORDER)])
    db.add(AuditLog(workspace_id=1, action="ingestion.batch.completed", resource_id=batch.id, created_at=when))
    return {
        "kind": "main", "object": "sales_orders", "fields": {name: name for name in columns},
        "source": {"table_name": table},
    }


def publish(db: Session, bindings: list[dict], when: datetime) -> int:
    mapping = MappingVersion(
        workspace_id=1, created_by=10, created_at=when,
        draft={"bindings": bindings, "enabled_paths": [], "joins": []}, yaml="",
    )
    db.add(mapping)
    db.flush()
    return mapping.id


@dataclass
class Case:
    app: FastAPI
    client: TestClient
    factory: sessionmaker[Session]
    original: dict
    first: datetime
    run_id: int
    step_id: int
    caller: PermissionContext


@pytest.fixture
def case(tmp_path: Path, empty_sqlite_schema: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Case]:
    file = tmp_path / "business.db"
    copyfile(empty_sqlite_schema, file)
    engine = create_engine("sqlite+pysqlite:///" + file.as_posix())
    factory = sessionmaker(engine)
    secret = CredentialCipher(Fernet.generate_key().decode("ascii"))
    app = FastAPI()
    app.state.session_factory = factory
    app.state.sqlite_session_lock = None
    app.state.credential_cipher = secret
    for router in (connectors.router, runs.router, reconcile.router):
        app.include_router(router)
    initial = operator(10)
    first = utc_now() - timedelta(days=3)
    with factory.begin() as db:
        original = land(db, "raw_original", 10, first)
        publish(db, [original], first)
        found = find_order(db, initial, ORDER, lock=False)
        assert found is not None
        db.add(Control(workspace_id=1, version=1, mode="controlled", halted=False))
        db.add(Connector(
            id=1, workspace_id=1, code="sales-webhook", name="销售通知", kind="webhook",
            version=1, settings=SETTINGS, credentials=secret.encrypt(dumps({"token": "synthetic"})),
            enabled=True, verified=True,
        ))
        db.add(ConnectorHistory(
            connector_id=1, version=1, status="verified", created_at=first,
            snapshot={"name": "销售通知", "kind": "webhook", "target_label": "sales", "settings": SETTINGS},
        ))
        row = Run(
            workspace_id=1, order_no=ORDER, contract_no=found.contract, amount=found.amount,
            source_batch=found.batch, source_position=found.position, source_department=10,
            source_owner=10, source_version=found.version, source_mapping_id=found.mapping_id,
            source_witness=found.witness, idempotency_key="original-request", intent="original-intent",
            mode="controlled", control_version=1, status="compensation", version=1,
            operator_id=10, authority=state.protect(secret, initial), approval=state.protect(secret, initial),
        )
        db.add(row)
        db.flush()
        db.add(Step(
            run_id=row.id, workspace_id=1, connector_id=1, connector_version=1, position=0,
            action="webhook_notify", external_no="earlier", status="succeeded", receipt_no="receipt-A",
            attempt=1,
        ))
        step = Step(
            run_id=row.id, workspace_id=1, connector_id=1, connector_version=1, position=1,
            action="webhook_notify", external_no=KEY, status="unknown", attempt=1,
            business_key=stamp([ORDER, ("gateway_notice", "https://evidence.invalid", "sales"), "gateway_notify"]),
            target_snapshot=state.encode_target(secret, Target("webhook", SETTINGS, {"token": "synthetic"})),
        )
        db.add(step)
        db.flush()
        run_id, step_id = row.id, step.id

    with TestClient(app) as client:
        fixture = Case(app, client, factory, original, first, run_id, step_id, initial)
        # 只替换独立树缺席的共享身份入口，保留真实请求、原始行、状态和审计。
        for dependency in (access.async_web, get_web_context):
            app.dependency_overrides[dependency] = lambda: fixture.caller
        monkeypatch.setattr(WebAuthority, "recheck", lambda self, db, **kwargs: operator(self.user_id))
        monkeypatch.setattr(access, "require_fresh_web_authority", lambda *args: None)
        monkeypatch.setattr(state, "require_fresh_web_authority", lambda *args: None)
        for module in (connectors, runs, stops):
            monkeypatch.setattr(module, "current_web_operation_condition", lambda *args: true())
        yield fixture
    engine.dispose()


def test_ac01_stop_count_follows_executed_mapping_and_all_bindings(case: Case) -> None:
    stop = stops.ExternalStops(case.app)
    with case.factory.begin() as db:
        row = db.get_one(Run, case.run_id)
        row.status = "stop"
        db.flush()
        identifier = literal(str(row.id))
        assert db.scalar(select(stop.visible(case.caller, identifier, db=db)))
        assert stop.load(db, case.caller, str(row.id), lock=False) is not None
        built = select(Run.id).where(order_scope(db, case.caller, require_unique=True))
        publish(db, [case.original], utc_now())
        assert db.scalars(built).all() == []
        assert stop.load(db, case.caller, str(row.id), lock=False) is None
        partial = land(db, "raw_other", 20, utc_now(), partial=True)
        row.source_mapping_id = publish(db, [case.original, partial], utc_now())
        db.flush()
        # 部门 20 的同号来源只映射业务号，仍须参与部门 10 的判重。
        assert find_order(db, case.caller, ORDER, lock=False) is None
        assert db.scalar(select(stop.visible(case.caller, identifier, db=db))) is False


def test_ac01_recovery_and_m6_hide_replaced_original_even_with_correct_versions(case: Case) -> None:
    with case.factory.begin() as db:
        replacement = land(db, "raw_replacement", 20, utc_now())
        publish(db, [replacement], utc_now())
    case.caller = operator(20)
    body = {"steps": [{"connector_id": 1, "connector_version": 1, "action": "webhook_notify"}]}
    for version in (1, 999):
        recovery = case.client.post(f"{ROOT}/runs/{case.run_id}/recover", json=body | {"version": version})
        check = case.client.post(
            f"{ROOT}/runs/{case.run_id}/steps/{case.step_id}/reconcile",
            json={"version": version, "action": "check"},
        )
        assert recovery.status_code == check.status_code == 404
        assert recovery.json() == check.json()
    with case.factory() as db:
        row = db.get_one(Run, case.run_id)
        assert row.source_department == row.source_owner == row.operator_id == 10
        assert row.version == 1


def test_ac01_same_physical_original_can_recover_after_republish_and_target_version(case: Case) -> None:
    class ApprovalPort:
        def __init__(self) -> None:
            self.retired: list[str] = []

        def retire(self, db: Session, workspace: int, kind: str, object_id: str) -> None:
            assert workspace == 1 and kind == "external"
            self.retired.append(object_id)

        def open(
            self, db: Session, workspace: int, kind: str, object_id: str, *,
            fact_version: str, recheck: Recheck | None = None,
        ) -> StopRef:
            assert workspace == 1 and kind == "external" and object_id == str(case.run_id)
            assert recheck is not None and recheck(db).user_id == 10
            return StopRef(9, 1, fact_version, "open")

    port = ApprovalPort()
    case.app.state.stops = port
    with case.factory.begin() as db:
        row = db.get_one(Run, case.run_id)
        row.status, row.proposal_id = "stop", 8
        step = db.get_one(Step, case.step_id)
        step.status, step.target_snapshot = "pending", None
        connector = db.get_one(Connector, 1)
        step.business_key = stamp([ORDER, target_identity(connector), "gateway_notify"])
        connector.version = 2
        original_batch, original_position = row.source_batch, row.source_position
        new_mapping = publish(db, [case.original], utc_now())
    recovered = case.client.post(f"{ROOT}/runs/{case.run_id}/recover", json={
        "version": 1,
        "steps": [{"connector_id": 1, "connector_version": 2, "action": "webhook_notify"}],
    })
    assert recovered.status_code == 202, recovered.text
    value = recovered.json()
    assert value["proposal_id"] == 9 and port.retired == [str(case.run_id)]
    assert value["steps"][0]["receipt_no"] == "receipt-A"
    assert value["steps"][1]["external_no"] == KEY and value["steps"][1]["connector_version"] == 2
    with case.factory() as db:
        row = db.get_one(Run, case.run_id)
        assert (row.source_batch, row.source_position) == (original_batch, original_position)
        assert row.source_mapping_id == new_mapping


def test_ac01_submit_reloads_breaker_after_business_key_reservation(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def switched(*args: object) -> None:
        with case.factory.begin() as db:
            control = db.get_one(Control, 1)
            control.halted = True
            control.version += 1

    monkeypatch.setattr(runs, "lock_submission_keys", switched)
    reply = case.client.post(f"{ROOT}/runs", json={
        "order_no": ORDER, "idempotency_key": "awaited-key",
        "steps": [{"connector_id": 1, "connector_version": 1, "action": "webhook_notify"}],
    })
    assert reply.status_code == 409 and "放权配置已变更" in reply.text
    with case.factory() as db:
        assert db.scalar(select(Run.id).where(Run.idempotency_key == "awaited-key")) is None
        assert db.get_one(Control, 1).halted


def test_ac01_submit_locks_control_after_target_and_authority(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sequence = []
    use_control, use_target, use_actor = runs.control, runs.target_for, runs.actor

    def control(db, workspace, *, lock=False, write=False):
        if lock:
            sequence.append("control")
        return use_control(db, workspace, lock=lock, write=write)

    def target(*args, **kwargs):
        sequence.append("target")
        return use_target(*args, **kwargs)

    def actor(*args, **kwargs):
        sequence.append("authority")
        return use_actor(*args, **kwargs)

    class ApprovalPort:
        def open(self, *args, **kwargs):
            return StopRef(99, 1, kwargs["fact_version"], "open")

    case.app.state.stops = ApprovalPort()
    monkeypatch.setattr(runs, "control", control)
    monkeypatch.setattr(runs, "target_for", target)
    monkeypatch.setattr(runs, "actor", actor)
    with case.factory.begin() as db:
        db.get_one(Step, case.step_id).business_key = "sample-only"
    reply = case.client.post(f"{ROOT}/runs", json={
        "order_no": ORDER, "idempotency_key": "new-order-key",
        "steps": [{"connector_id": 1, "connector_version": 1, "action": "webhook_notify"}],
    })
    assert reply.status_code == 202, reply.text
    assert sequence == ["target", "authority", "control"]


@pytest.mark.parametrize("department", [2147483648, 9999999999])
def test_ac01_source_identity_outside_database_width_cannot_be_submitted(
    case: Case, department: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case.caller = replace(case.caller, data_scope=DataScope.ALL)
    monkeypatch.setattr(WebAuthority, "recheck", lambda *args, **kwargs: case.caller)

    class ApprovalPort:
        def open(self, *args, **kwargs):
            return StopRef(99, 1, kwargs["fact_version"], "open")

    case.app.state.stops = ApprovalPort()
    with case.factory.begin() as db:
        db.get_one(Step, case.step_id).business_key = "sample-only"
        original = land(db, "raw_new_mapping", department, utc_now())
        publish(db, [original], utc_now())
        row = db.get_one(Run, case.run_id)
        row.source_batch = db.scalars(
            select(IngestionBatch.id).where(IngestionBatch.target_table == "raw_new_mapping")
        ).one()
        row.source_department = row.source_owner = None
        db.flush()
        assert db.scalars(select(Run.id).where(order_scope(db, case.caller))).all() == []
    response = case.client.post(f"{ROOT}/runs", json={
        "order_no": ORDER, "idempotency_key": "bad-organization",
        "steps": [{"connector_id": 1, "connector_version": 1, "action": "webhook_notify"}],
    })
    assert response.status_code == 409
    assert "原单的部门或负责人" in response.json()["detail"]
    with case.factory() as db:
        assert db.scalar(select(Run.id).where(Run.idempotency_key == "bad-organization")) is None


def test_ac01_largest_supported_organization_id_matches_single_and_batch_scope(case: Case) -> None:
    caller = replace(case.caller, data_scope=DataScope.ALL)
    with case.factory.begin() as db:
        original = land(db, "raw_largest_organization", 2_147_483_647, utc_now())
        publish(db, [original], utc_now())
        found = find_order(db, caller, ORDER, lock=False)
        assert found is not None and found.department == found.owner == 2_147_483_647
        row = db.get_one(Run, case.run_id)
        row.source_batch, row.source_position = found.batch, found.position
        row.source_department, row.source_owner = found.department, found.owner
        row.source_mapping_id, row.source_witness = found.mapping_id, found.witness
        db.flush()
        assert db.scalars(select(Run.id).where(order_scope(db, caller, require_unique=True))).all() == [row.id]


@pytest.mark.parametrize("occupied", ["source", "target"])
def test_ac01_dispatch_policy_checks_control_after_business_lock_window(
    case: Case, occupied: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sequence = []
    source, target, control = policy.run_order, policy.step_target, policy.control

    def switched(db):
        if not sequence:
            row = db.get_one(Control, 1)
            row.version += 1
            row.halted = True
        sequence.append(occupied)

    def source_gate(db, *args, **kwargs):
        if occupied == "source" and kwargs.get("lock_source", True):
            switched(db)
        return source(db, *args, **kwargs)

    def target_gate(db, *args, **kwargs):
        if occupied == "target":
            switched(db)
        return target(db, *args, **kwargs)

    def control_gate(db, *args, **kwargs):
        if kwargs.get("lock"):
            sequence.append("control")
        return control(db, *args, **kwargs)

    monkeypatch.setattr(policy, "run_order", source_gate)
    monkeypatch.setattr(policy, "step_target", target_gate)
    monkeypatch.setattr(policy, "control", control_gate)
    with case.factory() as db, pytest.raises(HTTPException, match="全局熔断或放权配置已变更"):
        policy.release_step(db, case.app, db.get_one(Run, case.run_id), db.get_one(Step, case.step_id))
    assert sequence == [occupied, "control"]


def test_ac01_breaker_commits_workspace_history_in_its_own_transaction(case: Case) -> None:
    result = case.client.put(f"{ROOT}/control", json={"version": 1, "mode": "controlled", "halted": True})
    assert result.status_code == 200 and result.json()["halted"]
    with case.factory() as db:
        snapshot = db.scalars(select(ControlHistory)).one()
        assert snapshot.workspace_id == 1 and snapshot.actor_id == case.caller.user_id
        assert snapshot.before["halted"] is False and snapshot.after["halted"] is True
    workspace_fk = next(iter(ControlHistory.workspace_id.property.columns[0].foreign_keys))
    assert workspace_fk.target_fullname == "external_control.workspace_id"


def test_ac01_two_replay_times_use_public_historical_target_selection(case: Case) -> None:
    disabled_at = case.first + timedelta(days=1)
    with case.factory.begin() as db:
        control = db.get_one(Control, 1)
        control.mode = "replay"
        connector = db.get_one(Connector, 1)
        connector.version, connector.enabled, connector.verified = 2, False, False
        connector.name = "停用后名称"
        db.add(ConnectorHistory(
            connector_id=1, version=2, status="disabled", created_at=disabled_at,
            snapshot={"name": "停用后名称", "kind": "webhook", "settings": SETTINGS},
        ))
    observed = []
    for index, cutoff in enumerate((
        disabled_at - timedelta(hours=2), disabled_at - timedelta(hours=1), disabled_at + timedelta(hours=1),
    ), 1):
        version = 1 if cutoff < disabled_at else 2
        params = {"as_of": cutoff.astimezone(timezone(timedelta(hours=8))).isoformat()}
        chosen = case.client.get(f"{ROOT}/connectors/1/selection", params=params)
        assert chosen.status_code == 200, chosen.text
        assert chosen.json()["version"] == version and "settings" not in chosen.json()
        assert chosen.json()["name"] == ("销售通知" if version == 1 else "停用后名称")
        reply = case.client.post(f"{ROOT}/runs", json={
            "order_no": ORDER, "idempotency_key": f"replay-time-{index}", "as_of": params["as_of"],
            "steps": [{"connector_id": 1, "connector_version": version, "action": "webhook_notify"}],
        })
        assert reply.status_code == 202, reply.text
        observed.append(reply.json()["evaluation"]["status"])
    assert observed == ["evaluated", "evaluated", "missing"]
    now = datetime.now(UTC).isoformat()
    assert case.client.get(f"{ROOT}/connectors/1/selection", params={"as_of": now}).json()["version"] == 2


def test_ac01_grant_end_date_includes_entire_last_second(case: Case) -> None:
    boundary = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
    with case.factory.begin() as db:
        for offset, amount in ((-1, "100"), (0, "200")):
            instant = boundary + timedelta(microseconds=offset)
            db.add(Grant(
                workspace_id=1, connector_id=1, connector_version=1, action="webhook_notify",
                object_type="sales_order", max_amount=Decimal(amount), actor_id=10,
                authority="synthetic", created_at=instant, expires_at=instant,
            ))
    for key in ("to", "expires_to"):
        grants = case.client.get(f"{ROOT}/grants", params={key: "2026-12-11T23:59:59.999999+08:00"})
        assert grants.status_code == 200, grants.text
        assert [Decimal(row["max_amount"]) for row in grants.json()["items"]] == [Decimal(100)]


@pytest.mark.parametrize(("switch_before_post", "rotate"), [(False, False), (True, False), (True, True)])
def test_ac01_unknown_retry_after_fresh_authoritative_absence_reuses_only_its_key(
    case: Case, switch_before_post: bool, rotate: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_absence = False
    sent: list[dict] = []
    last_request = False
    capability_reads = 0
    rotated = False

    def external(request: httpx.Request) -> httpx.Response:
        nonlocal capability_reads
        assert request.headers["Authorization"] == ("Bearer rotated" if rotated else "Bearer synthetic")
        if request.url.path == "/makb/capabilities":
            if last_request:
                capability_reads += 1
                if switch_before_post and capability_reads == 2:
                    with case.factory.begin() as db:
                        control = db.get_one(Control, 1)
                        control.halted = True
                        control.version += 1
            return httpx.Response(200, json={
                "identity": IDENTITY, "field_map": SETTINGS["field_map"],
                "can_write": True, "can_read_receipt": True, "unique_external_key": True,
                "collaboration_only": True,
            })
        if request.method == "GET":
            assert request.url.path.endswith("/" + KEY)
            return httpx.Response(200, json={
                "identity": IDENTITY, "external_no": KEY, "status": "absent",
                "absence_final": final_absence,
            })
        sent.append(loads(request.content))
        assert request.headers["Idempotency-Key"] == KEY
        return httpx.Response(200, json={"external_no": KEY, "status": "accepted", "receipt_no": "receipt-B"})

    case.app.state.external_transport = httpx.MockTransport(external)
    path = f"{ROOT}/runs/{case.run_id}/steps/{case.step_id}/reconcile"
    rejected = case.client.post(path, json={"version": 1, "action": "retry"})
    assert rejected.status_code == 200, rejected.text
    assert not rejected.json()["steps"][1]["can_retry"] and not sent
    final_absence = True
    proof = case.client.post(path, json={"version": rejected.json()["version"], "action": "check"})
    assert proof.status_code == 200, proof.text
    assert proof.json()["steps"][1]["can_retry"] and not sent
    with case.factory.begin() as db:
        db.get_one(Step, case.step_id).absence_confirmed_at = utc_now() - timedelta(minutes=6)
    expired = case.client.post(path, json={"version": proof.json()["version"], "action": "retry"})
    assert expired.status_code == 200, expired.text
    assert not sent and expired.json()["steps"][1]["can_retry"]
    last_request = True
    retried = case.client.post(path, json={"version": expired.json()["version"], "action": "retry"})
    assert retried.status_code == 200, retried.text
    if switch_before_post:
        assert retried.json()["status"] == "compensation" and not sent
        assert [step["receipt_no"] for step in retried.json()["steps"]] == ["receipt-A", None]
        with case.factory.begin() as db:
            control = db.get_one(Control, 1)
            control.halted = False
            control.version += 1
            if rotate:
                connector = db.get_one(Connector, 1)
                connector.version = 2
                connector.credentials = case.app.state.credential_cipher.encrypt(dumps({"token": "rotated"}))
        if rotate:
            rotated = True
            case.caller = replace(case.caller, web_auth_version=2)

            def fresh_only(self: WebAuthority, *args, **kwargs):
                if self.auth_version != 2:
                    raise HTTPException(403, "原审批会话已撤回")
                return case.caller

            monkeypatch.setattr(WebAuthority, "recheck", fresh_only)
        refreshed = case.client.post(path, json={"version": retried.json()["version"], "action": "check"})
        assert refreshed.status_code == 200, refreshed.text
        assert not sent

        class ApprovalPort:
            def retire(self, *args):
                pass

            def open(self, *args, **kwargs):
                return StopRef(131, 1, kwargs["fact_version"], "open")

        case.app.state.stops = ApprovalPort()
        recovery = case.client.post(f"{ROOT}/runs/{case.run_id}/recover", json={
            "version": refreshed.json()["version"],
            "steps": [{"connector_id": 1, "connector_version": 2 if rotate else 1, "action": "webhook_notify"}],
        })
        assert recovery.status_code == 202, recovery.text
        assert refreshed.json()["can_recover"]
        source = stops.ExternalStops(case.app)
        with case.factory.begin() as db:
            facts = source.load(db, case.caller, str(case.run_id), lock=True)
            assert facts is not None
            source.decided(db, case.caller, str(case.run_id), 131, approved=True, fact_version=facts.fact_version)
        with case.factory() as db:
            row = db.get_one(Run, case.run_id)
            assert row.task_id is None and row.status == "compensation"
            assert db.get_one(Step, case.step_id).absence_confirmed_at is None
            version = row.version
        assert not sent
        checked = case.client.post(path, json={"version": version, "action": "check"})
        assert checked.status_code == 200 and checked.json()["steps"][1]["can_retry"]
        retried = case.client.post(path, json={"version": checked.json()["version"], "action": "retry"})
        assert retried.status_code == 200, retried.text
        assert retried.json()["status"] == "completed"
        assert [step["receipt_no"] for step in retried.json()["steps"]] == ["receipt-A", "receipt-B"]
        assert len(sent) == 1 and sent[0]["external_no"] == KEY
        assert case.client.post(path, json={"version": checked.json()["version"], "action": "retry"}).status_code == 409
        assert len(sent) == 1
        return
    assert retried.json()["status"] == "completed"
    assert [step["receipt_no"] for step in retried.json()["steps"]] == ["receipt-A", "receipt-B"]
    assert len(sent) == 1 and sent[0]["external_no"] == KEY
