"""AC-01 台账通过真实登录、落仓和公开列表验证行域与原仓更正实时生效。"""

from copy import deepcopy
from datetime import UTC, datetime
from secrets import token_urlsafe
from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace
from app.infra.worker_queue import utc_now
from app.modules.external_actions.models import Run, Step
from app.modules.ingestion.models import IngestionBatch
from tests.test_spec07_actions_perf import assert_ledger_headers, seed_ledgers, warehouse_orders
from tests.test_spec07_actions_protected_http import (
    ORDER,
    ROOT,
    Case,
    LoopbackTransport,
    Target,
    accepted,
    bind_external_http,
    case,
    target,
)
from tests.test_spec07_actions_slice import configured
from tests.test_system_contract import (
    API,
    USERS,
    JsonObject,
    OpenClient,
    admin_token,
    assert_status,
    create_role,
    headers,
    role_payload,
)

__all__ = ["case", "target"]
pytestmark = pytest.mark.slow
PREFIX = "SA-S1-LOAD-"
CREATED = datetime(2026, 1, 1, tzinfo=UTC)
MAPPINGS = f"{API}/ontology/mappings/versions"


@pytest.mark.sqlite_slow
@pytest.mark.parametrize("route", ["runs", "compensations"])
def test_ac01_sqlite_ledger_reports_warehouse(
    route: str, open_client: OpenClient, isolated_env: dict[str, str],
    target: Target, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_url(isolated_env["DATABASE_URL"]).get_backend_name() == "sqlite"
    bind_external_http(target, monkeypatch)
    monkeypatch.setenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "https://evidence.invalid")
    with open_client() as client:
        app = cast(FastAPI, client.app)
        admin = admin_token(client, isolated_env)
        password = token_urlsafe(24)
        demo = accepted(client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(admin),
            json={"code": "ledger-warehouse", "initial_passwords": dict.fromkeys(
                ("chair", "finance-clerk"), password,
            )},
        ), 201)
        workspace = demo["workspace"]["id"]
        ledger = Case(
            client, app, target, workspace, headers(admin, workspace),
            {account["role"]: account for account in demo["accounts"]}, password, workspace,
        )
        app.state.external_transport = LoopbackTransport()
        _, steps = configured(ledger)
        run = accepted(ledger.submit(ledger.login("老板"), "ledger-warehouse", steps), 202)
        status = "replayed" if route == "runs" else "compensation"
        if route == "compensations":
            # 模拟已落账的外部响应中断，公开读路径走真实原仓。
            with app.state.session_factory.begin() as db:
                db.get_one(Run, run["id"]).status = status
                first, second = run["steps"]
                succeed = db.get_one(Step, first["id"])
                succeed.status, succeed.receipt_no = "succeeded", "sqlite-receipt-0"
                db.get_one(Step, second["id"]).status = "unknown"

        response = client.get(f"{ROOT}/{route}", headers=ledger.login("财务专员"), params={"q": ORDER})
        page = accepted(response, 200)
        (item,) = page["items"]
        assert (page["total"], item["id"], item["order_no"], item["status"]) == (
            1, run["id"], ORDER, status,
        )
        assert [step["id"] for step in item["steps"]] == [step["id"] for step in run["steps"]]
        if route == "compensations":
            assert [(step["status"], step["receipt_no"]) for step in item["steps"]] == [
                ("succeeded", "sqlite-receipt-0"), ("unknown", None),
            ]
        assert_ledger_headers(response)


def check_page(
    case: Case, auth: dict[str, str], status: str,
    runs: list[Run], *, offset: int = 0, limit: int = 20, filters: dict[str, str] | None = None,
) -> None:
    route = "compensations" if status == "compensation" else "runs"
    state_filter = {"status": status} if route == "runs" else {}
    response = case.client.get(f"{ROOT}/{route}", headers=auth, params={
        "q": PREFIX, "offset": offset, "limit": limit, **state_filter, **(filters or {}),
    })
    result = accepted(response, 200)
    visible = runs[offset:offset + limit]
    assert (result["total"], result["offset"], result["limit"]) == (len(runs), offset, limit)
    assert [(item["id"], item["order_no"], item["status"]) for item in result["items"]] == [
        (run.id, run.order_no, status) for run in visible
    ]
    for item, run in zip(result["items"], visible, strict=True):
        expected = [
            ("succeeded", f"protected-{run.id}-0"),
            ("unknown", None) if status == "compensation" else ("succeeded", f"protected-{run.id}-1"),
        ]
        assert [(step["status"], step["receipt_no"]) for step in item["steps"]] == expected
    assert_ledger_headers(response)


@pytest.mark.system_postgres
def test_ac01_postgres_ledger_rechecks_scope_source_identity_and_coverage(case: Case) -> None:
    chair, finance, sales = (case.login(role) for role in ("老板", "财务专员", "销售专员"))
    _, steps = configured(case)
    original = accepted(case.submit(chair, "ledger-protected-source", steps), 202)
    sales_profile = accepted(case.client.get(f"{API}/auth/me", headers=sales), 200)
    sessions = case.app.state.session_factory
    seed_ledgers(sessions, case.site, case.foreign, sales_profile, original["id"], rows=2)

    with sessions.begin() as db:
        seeded = db.scalars(select(Run).where(Run.order_no.startswith(PREFIX))).all()
        rows = {int(run.order_no.removeprefix(PREFIX)): run for run in seeded}
        one, two, three, four = (rows[index] for index in (1, 2, 3, 4))

        # 两个合法动作共享同一条原单。另一厂的同号动作伪指向甲厂同一物理行。
        two.order_no, two.source_position = one.order_no, one.source_position
        foreign = rows[10]
        foreign.order_no, foreign.source_position = one.order_no, one.source_position
        foreign.source_department, foreign.source_owner = one.source_department, one.source_owner
        foreign.status = "completed"
        for run in rows.values():
            run.created_at = CREATED
        # 按位置 1、0 的顺序重建步骤，使增加的 ID 与默认排序方向相反。
        for run in (one, two, three, four, *(rows[index] for index in range(5, 10))):
            old = list(db.scalars(select(Step).where(Step.run_id == run.id).order_by(Step.position)))
            assert [step.position for step in old] == [0, 1]
            for step in old:
                db.delete(step)
            db.flush()
            for prior in reversed(old):
                unknown = run.status == "compensation" and prior.position == 1
                db.add(Step(
                    run_id=run.id, workspace_id=case.site, connector_id=prior.connector_id,
                    connector_version=prior.connector_version, position=prior.position,
                    action=prior.action, external_no=prior.external_no,
                    status="unknown" if unknown else "succeeded", attempt=1,
                    receipt_no=None if unknown else f"protected-{run.id}-{prior.position}",
                ))
        db.add(Step(
            run_id=one.id, workspace_id=case.foreign, connector_id=steps[0]["connector_id"],
            connector_version=steps[0]["connector_version"], position=2,
            action=steps[0]["action"], external_no="foreign-ledger-step", status="succeeded",
            receipt_no="foreign-receipt", attempt=1,
        ))
        db.flush()
        for run in rows.values():
            db.expunge(run)

    completed, pending = [two, one], [four, three]
    # 同一权限和健康原仓连续核对两轮。
    for _ in range(2):
        check_page(case, finance, "completed", completed, limit=1)
        check_page(case, finance, "completed", completed, limit=1, offset=1)
        check_page(case, finance, "completed", completed, limit=1, offset=2)
        check_page(case, finance, "compensation", pending)
        check_page(case, finance, "completed", completed, filters={"q": one.order_no})
        check_page(case, finance, "completed", completed, filters={"q": one.contract_no})
        check_page(case, finance, "completed", [], filters={"q": "%"})
        check_page(case, finance, "completed", completed,
                   filters={"from": CREATED.isoformat(), "to": CREATED.isoformat()})

    assert_status(case.client.get(f"{ROOT}/runs/{foreign.id}", headers=finance), 404)
    assert_status(case.client.get(
        f"{ROOT}/runs", headers=finance | {"X-Workspace-Id": str(case.foreign)},
    ), 403)
    account = accepted(case.client.get(f"{API}/auth/me", headers=finance), 200)
    employee = f"{USERS}/{account['user_id']}"
    self_only = create_role(case.client, case.fde, role_payload("SELF_ONLY", permissions=["external:read"]))
    accepted(case.client.put(employee, headers=case.fde, json={"dept_id": sales_profile["dept_id"]}), 200)
    for route in ("runs", "compensations"):
        assert_status(case.client.get(f"{ROOT}/{route}", headers=finance), 401)
    moved = case.login("财务专员")
    check_page(case, moved, "completed", [])
    check_page(case, moved, "compensation", [rows[index] for index in range(9, 4, -1)])
    assert_status(case.client.get(f"{ROOT}/runs/{one.id}", headers=moved), 404)

    accepted(case.client.put(employee, headers=case.fde, json={"role_ids": [self_only["id"]]}), 200)
    self_reader = case.login("财务专员")
    check_page(case, self_reader, "completed", completed)
    check_page(case, self_reader, "compensation", pending)

    # 同部门错单和物理行缺失均不能进入总数或取页。
    with sessions.begin() as db:
        db.get_one(Run, two.id).source_position = 2
        db.get_one(Run, four.id).source_position = 999
    check_page(case, self_reader, "completed", [one])
    check_page(case, self_reader, "compensation", [three])
    with sessions.begin() as db:
        db.get_one(Run, two.id).source_position = 1
        db.get_one(Run, four.id).source_position = 4

    response = case.client.get(MAPPINGS, headers=case.fde)
    assert_status(response, 200)
    versions: list[JsonObject] = response.json()
    latest = max(versions, key=lambda v: v["id"])
    draft = accepted(case.client.get(f"{MAPPINGS}/{latest['id']}", headers=case.fde), 200)["draft"]
    restricted = deepcopy(draft)
    (binding,) = (item for item in restricted["bindings"] if item["object"] == "sales_orders")
    del binding["fields"]["owner_user_id"]
    active = accepted(case.client.post(MAPPINGS, headers=case.fde, json=restricted), 201)
    assert active["id"] > latest["id"]
    check_page(case, self_reader, "completed", [])
    check_page(case, self_reader, "compensation", [])
    accepted(case.client.post(MAPPINGS, headers=case.fde, json=draft), 201)
    check_page(case, self_reader, "completed", completed)
    check_page(case, self_reader, "compensation", pending)

    with sessions.begin() as db:
        load_batch = db.get_one(IngestionBatch, one.source_batch)
        raw = RawWorkspace(db.connection(), case.site)
        duplicate = IngestionBatch(
            workspace_id=case.site, target_table=load_batch.target_table,
            source_system=load_batch.source_system, sheet_name=load_batch.sheet_name,
            status="completed", row_count=1,
        )
        db.add(duplicate)
        db.flush()
        duplicate_id = duplicate.id
        table_name = load_batch.target_table
        columns = raw.columns(table_name)
        same_number = {
            "sales_order_no": one.order_no, "contract_no": one.contract_no,
            "order_amount": "200.01", "order_quantity": "35",
            "department_id": str(sales_profile["dept_id"]), "owner_user_id": str(one.source_owner),
        }
        raw.land(table_name, columns, duplicate_id, load_batch.source_system,
                 utc_now(), [(tuple(same_number.get(column) for column in columns), one.order_no)])
    check_page(case, self_reader, "completed", completed)
    check_page(case, self_reader, "compensation", pending)
    check_page(case, chair, "completed", completed)
    with sessions.begin() as db:
        db.get_one(Run, one.id).source_batch = duplicate_id
    check_page(case, chair, "completed", [two])
    with sessions.begin() as db:
        db.get_one(Run, one.id).source_batch = one.source_batch
    check_page(case, chair, "completed", completed)

    # 直接更正两个原单的所有者。下一笔公开请求立即应用已提交的原仓变更。
    with sessions.begin() as db:
        relation = warehouse_orders(db, one)
        changed = db.execute(relation.update().where(
            relation.c.ingest_batch_id == one.source_batch,
            relation.c[ROW_NUMBER.value].in_([1, 3]),
        ).values(owner_user_id=str(sales_profile["user_id"])))
        assert changed.rowcount == 2
    check_page(case, self_reader, "completed", [])
    check_page(case, self_reader, "compensation", [four])
    check_page(case, chair, "completed", [])
    check_page(case, chair, "compensation", [], filters={"q": three.order_no})
    assert_status(case.client.get(f"{ROOT}/runs/{one.id}", headers=chair), 404)
    assert_status(case.client.get(f"{ROOT}/runs/{three.id}", headers=self_reader), 404)

    with sessions.begin() as db:
        relation = warehouse_orders(db, one)
        for run in (one, three):
            restored = db.execute(relation.update().where(
                relation.c.ingest_batch_id == run.source_batch,
                relation.c[ROW_NUMBER.value] == run.source_position,
            ).values(owner_user_id=str(run.source_owner)))
            assert restored.rowcount == 1
    check_page(case, self_reader, "completed", completed)
    check_page(case, self_reader, "compensation", pending)
