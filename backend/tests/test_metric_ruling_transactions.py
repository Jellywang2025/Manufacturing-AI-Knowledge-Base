import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from threading import Barrier

import pytest
from httpx import Response
from sqlalchemy.orm import Session

from app.modules.ontology import router_ruling
from app.modules.system.models import AuditLog
from tests.test_knowledge_audit_migration import isolated_postgres_url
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
) -> Iterator[RulingCase]:
    postgres_url = os.environ.get("MAKB_RULING_TEST_POSTGRES_URL")
    if request.param == "sqlite-memory":
        monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    isolated = (
        isolated_postgres_url(postgres_url)
        if (request.param == "configured" and postgres_url)
        else nullcontext()
    )
    with isolated as database_url:
        if database_url is not None:
            monkeypatch.setenv("DATABASE_URL", database_url.get_secret_value())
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
