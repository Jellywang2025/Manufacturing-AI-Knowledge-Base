import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from threading import Barrier

import pytest
from httpx2 import Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.modules.ontology import router_ruling
from app.modules.ontology.access import RULING_CONFIRM as CONFIRM
from app.modules.ontology.access import RULING_CREATE as CREATE
from app.modules.ontology.ruling_models import RulingCard, RulingSnapshot, RulingVersion
from app.modules.system.models import AuditLog, DataScope, Role, RolePermission, User, Workspace
from tests.raw_warehouse_support import backend_pid, isolated_raw_database, wait_for_blocked_session
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates
from tests.test_knowledge_upload_atomicity import short_upload_session
from tests.test_metric_ruling_contract import (
    BEFORE_SWITCH,
    DISPATCH_FIELDS,
    DISPATCH_SHEET,
    FIRST_DAY,
    RULINGS,
    SHIP,
    SIGN,
    SWITCH_DAY,
    RulingCase,
    confirm,
    create_card,
    prepared_ruling_case,
    provision_ruling_case,
    read,
    snapshot,
)
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet
from tests.test_system_contract import OpenClient, assert_status


@pytest.fixture(params=["configured", "sqlite-memory"])
def case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[RulingCase]:
    postgres_url = os.environ.get("MAKB_RULING_TEST_POSTGRES_URL")
    if request.param == "configured" and not postgres_url:
        with prepared_ruling_case(
            request, open_client, isolated_env, sqlite_case_restore, sqlite_case_templates,
        ) as prepared:
            yield prepared
        return
    if request.param == "sqlite-memory":
        monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    isolated = (
        isolated_raw_database(postgres_url)
        if (request.param == "configured" and postgres_url)
        else nullcontext()
    )
    with isolated as database_url:
        if database_url is not None:
            monkeypatch.setenv("DATABASE_URL", database_url)
        with open_client() as client:
            yield provision_ruling_case(client, isolated_env)


def test_concurrent_ruling_confirmation_retries_and_the_same_date_cannot_be_replaced(
    case: RulingCase,
) -> None:
    card = create_card(case)
    gate = Barrier(2, timeout=15)

    def submit(method: str) -> Response:
        gate.wait()
        return case.client.post(
            f"{card}/versions",
            headers=case.owner,
            json={
                "method": method,
                "effective_on": FIRST_DAY,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, (SHIP, SIGN)))
    assert sorted(response.status_code for response in responses) == [201, 409]
    winner = next(response.json() for response in responses if response.status_code == 201)
    assert confirm(case, card, winner["method"], FIRST_DAY) == winner
    assert read(case.client, case.clerk, f"{card}/versions").json() == [winner]
    assert len(read(case.client, case.clerk, f"{card}/audit-logs").json()) == 1


@pytest.mark.skipif(
    not os.environ.get("MAKB_RULING_TEST_POSTGRES_URL"), reason="需要 PostgreSQL 账号行锁",
)
@pytest.mark.parametrize("case", ["configured"], indirect=True)
@pytest.mark.parametrize("operation", ["confirm", "published", "recalculated"])
@pytest.mark.parametrize("change", ["permission", "scope"])
@pytest.mark.slow
def test_ruling_rechecks_role_after_waiting_for_actor_lock(
    case: RulingCase, operation: str, change: str,
) -> None:
    card = create_card(case)
    card_id = int(card.rsplit("/", 1)[-1])
    user_id = case.card_input["owner_user_id"]
    assert isinstance(user_id, int)
    role_id = int(case.role_id)
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]
    if operation == "confirm":
        target = f"{card}/versions"
        payload = {"method": SHIP, "effective_on": FIRST_DAY}
        permission = CONFIRM
    else:
        confirm(case, card, SHIP, FIRST_DAY)
        target = f"{card}/snapshots"
        payload = {"business_date": BEFORE_SWITCH, "mode": operation}
        if operation == "recalculated":
            payload["method"] = SHIP
        permission = CREATE

    def history(db: Session) -> tuple[int | None, int | None, int | None]:
        return (
            db.scalar(select(func.count()).select_from(RulingVersion).where(
                RulingVersion.card_id == card_id,
            )),
            db.scalar(select(func.count()).select_from(RulingSnapshot).where(
                RulingSnapshot.card_id == card_id,
            )),
            db.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.workspace_id == case.workspace_id,
                AuditLog.resource_id == card_id,
                AuditLog.action == f"ontology.ruling.{operation}",
            )),
        )

    with ThreadPoolExecutor(max_workers=1) as pool, factory() as changing:
        before = history(changing)
        actor = changing.get(User, user_id, with_for_update=True)
        assert actor is not None
        auth_version = actor.auth_version
        pending = pool.submit(case.client.post, target, headers=case.owner, json=payload)
        wait_for_blocked_session(factory, backend_pid(changing))
        # 只调整有效权限，独立验证最终门禁。组织管理正式入口另有会话版本失效。
        if change == "permission":
            changing.execute(delete(RolePermission).where(
                RolePermission.role_id == role_id, RolePermission.permission_code == permission,
            ))
        else:
            role = changing.get(Role, role_id)
            assert role is not None
            role.data_scope = DataScope.SELF_ONLY
        changing.commit()
        result = pending.result(timeout=10)

    assert_status(result, 403)
    with factory() as db:
        actor = db.get(User, user_id)
        assert actor is not None and actor.auth_version == auth_version
        assert history(db) == before


@pytest.mark.skipif(
    not os.environ.get("MAKB_RULING_TEST_POSTGRES_URL"), reason="需要 PostgreSQL 业务行锁",
)
@pytest.mark.parametrize("case", ["configured"], indirect=True)
@pytest.mark.parametrize("operation", ["create", "confirm", "published", "recalculated"])
@pytest.mark.slow
def test_ruling_validates_web_session_after_waiting_for_business_lock(
    case: RulingCase, operation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, payload = RULINGS, case.card_input
    model, lock_id = Workspace, case.workspace_id
    if operation != "create":
        card = create_card(case)
        model, lock_id = RulingCard, int(card.rsplit("/", 1)[-1])
        if operation == "confirm":
            target, payload = f"{card}/versions", {"method": SHIP, "effective_on": FIRST_DAY}
        else:
            confirm(case, card, SHIP, FIRST_DAY)
            target, payload = f"{card}/snapshots", {"business_date": BEFORE_SWITCH, "mode": operation}
            if operation == "recalculated":
                payload["method"] = SHIP
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]

    def saved() -> tuple[list[int], ...]:
        with factory() as db:
            return tuple(
                list(db.scalars(statement)) for statement in (
                    select(RulingCard.id).order_by(RulingCard.id),
                    select(RulingVersion.id).order_by(RulingVersion.id),
                    select(RulingSnapshot.id).order_by(RulingSnapshot.id),
                    select(AuditLog.id).where(
                        AuditLog.workspace_id == case.workspace_id,
                        AuditLog.action == f"ontology.ruling.{operation}",
                    ).order_by(AuditLog.id),
                )
            )

    before = saved()
    short, expire = short_upload_session(case.client.app, case.owner, monkeypatch)  # type: ignore[arg-type]
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as blocker:
        assert blocker.get(model, lock_id, with_for_update=True) is not None
        pending = pool.submit(case.client.post, target, headers=short, json=payload)
        wait_for_blocked_session(factory, backend_pid(blocker))
        expire()
        blocker.commit()
        response = pending.result(timeout=10)

    assert_status(response, 401)
    assert saved() == before
    assert_status(case.client.post(target, headers=case.owner, json=payload), 201)
    assert saved() != before


def test_card_and_published_result_retries_preserve_the_original(
    case: RulingCase,
) -> None:
    card = create_card(case)
    assert create_card(case) == card
    assert len(read(case.client, case.clerk, RULINGS).json()) == 1
    confirm(case, card, SHIP, FIRST_DAY)
    original = snapshot(case, card, BEFORE_SWITCH)
    backdated = confirm(case, card, SIGN, "2026-05-12")
    assert snapshot(case, card, BEFORE_SWITCH) == original
    rerun = snapshot(case, card, BEFORE_SWITCH, method=SIGN)
    assert rerun["version_id"] == backdated["id"]
    assert snapshot(case, card, BEFORE_SWITCH, method=SIGN) == rerun
    assert len(read(case.client, case.clerk, f"{card}/snapshots").json()) == 2
    outcome = case.client.put(
        f"{card}/versions/{backdated['id']}",
        headers=case.owner,
        json={"method": SHIP, "effective_on": SWITCH_DAY},
    )
    assert_status(outcome, 404, 405)


def test_failed_commit_does_not_leave_partial_ruling_history(
    case: RulingCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = create_card(case)
    payload = {"method": SHIP, "effective_on": FIRST_DAY}

    def reject_audit(
        db: Session, actor: int, workspace: int, _action: str, resource: int, **_snapshots: object,
    ) -> None:
        # 审计写入违反非空约束，确认必须随本事务回滚。
        db.add(AuditLog(user_id=actor, workspace_id=workspace, resource_id=resource))

    with monkeypatch.context() as fault:
        fault.setattr(router_ruling, "audit", reject_audit)
        denied = case.client.post(f"{card}/versions", headers=case.owner, json=payload)
    assert_status(denied, 409)
    assert read(case.client, case.clerk, f"{card}/versions").json() == []
    assert read(case.client, case.clerk, f"{card}/audit-logs").json() == []
    assert confirm(case, card, SHIP, FIRST_DAY)["version"] == 1


def test_snapshot_preserves_landed_trace_key_and_decimal_precision(case: RulingCase) -> None:
    exact = "1." + "0" * 62 + "1"
    batch = land_sheet(
        case.client,
        case.admin,
        DISPATCH_SHEET,
        ["来源单号", *DISPATCH_FIELDS.values()],
        [
            (" ERP-R019 ", "WH-019", "0007", exact, "2026-05-12", "2026-05-13", exact),
            ("ERP-R019", "WH-020", "0007", 0, "2026-05-12", "2026-05-13", 0),
        ],
    )
    mapping_id = case.card_input["mapping_version_id"]
    draft = read(case.client, case.admin, f"{MAPPINGS}/versions/{mapping_id}").json()["draft"]
    shipment = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    shipment["source"]["batch_id"] = batch
    mapping = activate(case.client, case.admin, draft)
    precision_case = replace(
        case,
        card_input={
            **case.card_input,
            "mapping_version_id": mapping["id"],
            "batch_id": batch,
        },
    )
    card = create_card(precision_case)
    details = read(case.client, case.clerk, card).json()
    assert details["provenance"]["raw_doc_nos"] == [" ERP-R019 ", "ERP-R019"]
    assert {Decimal(item["value"]) for item in details["comparison"]} == {Decimal(exact)}
    confirm(case, card, SHIP, FIRST_DAY)
    assert Decimal(snapshot(case, card, BEFORE_SWITCH)["value"]) == Decimal(exact)
    confirm(case, card, SIGN, SWITCH_DAY)
    assert Decimal(snapshot(case, card, BEFORE_SWITCH, method=SIGN)["value"]) == Decimal(exact)
