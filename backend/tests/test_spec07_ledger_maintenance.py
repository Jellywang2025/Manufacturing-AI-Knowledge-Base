"""真 PG 双事务观察台账维护与在途读者。只用 04a 插件的隔离测试库。"""

import pytest
import sqlalchemy as sa

from app.infra.raw_warehouse import workspace_namespace
from app.modules.external_actions.models import Run, RunEvent, Step
from tests.spec07_ledger_locks import during_read
from tests.test_spec07_actions_protected_http import ROOT, Case, accepted
from tests.test_spec07_ledger_integrity import (
    case,
    finance,
    install_when_isolated,
    target,
)
from tests.test_system_contract import API

__all__ = ["case", "finance", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


def _routes(case: Case):
    number = "SA-S1-LOAD-000003"
    with case.app.state.session_factory.begin() as db:
        run = db.scalars(sa.select(Run).where(
            Run.workspace_id == case.site, Run.order_no == number,
        )).one()
        event = RunEvent(run_id=run.id, version=1, status=run.status, event="submitted",
                         snapshot={"order_no": number})
        db.add(event)
        db.flush()
        detail = f"{ROOT}/runs/{run.id}"
        history = f"{API}/workspaces/{case.site}/history"
        return [
            f"{ROOT}/runs?q={number}", f"{ROOT}/compensations?q={number}", detail,
            f"{detail}/history", f"{detail}/history/{event.id}",
            f"{history}?kind=external_run&q={number}",
            f"{history}?kind=external_run_event&q={number}",
        ]


@pytest.mark.parametrize("field", ["department_id", "owner_user_id"])
def test_authorized_snapshot_never_loses_rows(case: Case, finance, field: str) -> None:
    engine = case.app.state.database_engine
    schema = workspace_namespace(case.site)
    urls = _routes(case)
    expected = [accepted(case.client.get(url, headers=finance), 200) for url in urls]
    assert all(expected[i]["total"] == 1 for i in (0, 1, 3, 5, 6))
    assert expected[0]["items"][0] == expected[1]["items"][0] == expected[2]
    assert expected[4]["id"] == expected[3]["items"][0]["id"]
    table = f"{schema}.raw_sales_orders"
    predicate = "sales_order_no='SA-S1-LOAD-000003'"
    with engine.connect() as db:
        original = db.execute(sa.text(f"SELECT {field} FROM {table} WHERE {predicate}")).scalar_one()
        assert original

    def correct(db):
        return db.execute(sa.text(f"UPDATE {table} SET {field}=NULL WHERE {predicate}")).rowcount

    for index, url in enumerate(urls):
        with during_read(engine, schema, correct):
            page = case.client.get(url, headers=finance)
        assert accepted(page, 200) == expected[index]
        after = case.client.get(url, headers=finance)
        if index in (2, 3, 4):
            assert after.status_code == 404
        else:
            hidden = accepted(after, 200)
            assert hidden["total"] == 0 and hidden["items"] == []
        print(f"entry={index} current=200 after={after.status_code} hidden=True")
        with engine.begin() as db:
            assert db.execute(sa.text(
                f"UPDATE {table} SET {field}=:value WHERE {predicate}"
            ), {"value": original}).rowcount == 1
        assert accepted(case.client.get(url, headers=finance), 200) == expected[index]


def test_same_run_excludes_foreign_steps(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    number = "SA-S1-LOAD-000003"
    with sessions.begin() as db:
        run = db.scalars(sa.select(Run).where(
            Run.workspace_id == case.site, Run.order_no == number,
        )).one()
        step = db.scalars(sa.select(Step).where(Step.run_id == run.id, Step.position == 0)).one()
        identifier = run.id
        db.add(Step(
            run_id=identifier, workspace_id=case.foreign, connector_id=step.connector_id,
            connector_version=step.connector_version, position=2, action=step.action,
            external_no="foreign-ledger-step", status="succeeded", receipt_no="foreign-receipt",
            attempt=1,
        ))
    results = []
    for changed in (False, True):
        if changed:
            with sessions.begin() as db:
                db.execute(sa.update(Step).where(
                    Step.workspace_id == case.foreign, Step.run_id == identifier,
                ).values(receipt_no="foreign-receipt-2"))
        items = []
        for route in ("runs", "compensations"):
            response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": number})
            page = accepted(response, 200)
            assert response.headers["X-Ledger-Source"] == "warehouse" and page["total"] == 1
            items.append(page["items"][0])
        assert items[0] == items[1] and len(items[0]["steps"]) == 2
        assert [s["receipt_no"] for s in items[0]["steps"]] == [f"fixture-{identifier}", None]
        detail = accepted(case.client.get(f"{ROOT}/runs/{identifier}", headers=finance), 200)
        leaked = "foreign-receipt" in str(detail) or "foreign-ledger-step" in str(detail)
        print(f"foreign_update={changed} lists=2/2 detail={len(detail['steps'])} foreign={leaked}")
        results.append(not leaked and detail == items[0])
    assert results == [True, True]


@pytest.mark.parametrize("route", ["runs", "compensations"])
def test_no_auxiliary_copy_after_corrections(case: Case, finance, route: str) -> None:
    sessions = case.app.state.session_factory
    schema = workspace_namespace(case.site)
    key = "SA-S1-LOAD-000003"

    def read(count: int):
        response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": key})
        page = accepted(response, 200)
        assert page["total"] == len(page["items"]) == count
        assert response.headers["X-Ledger-Source"] == "warehouse"
        return response

    visible = read(1)
    row = visible.json()["items"][0]
    detail = f"{ROOT}/runs/{row['id']}"
    assert accepted(case.client.get(detail, headers=finance), 200) == row
    with sessions.begin() as db:
        department = db.scalar(sa.text(
            f"SELECT department_id FROM {schema}.raw_sales_orders WHERE sales_order_no=:key"
        ), {"key": key})
        assert department
        assert db.execute(sa.text(
            f"UPDATE {schema}.raw_sales_orders SET department_id=NULL WHERE sales_order_no=:key"
        ), {"key": key}).rowcount == 1
    read(0)
    assert case.client.get(detail, headers=finance).status_code == 404
    with sessions.begin() as db:
        assert db.execute(sa.text(
            f"UPDATE {schema}.raw_sales_orders SET department_id=:department WHERE sales_order_no=:key"
        ), {"key": key, "department": department}).rowcount == 1
        copies = db.execute(sa.text("""
            SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
            AND relname IN ('ledger_order_batch','ledger_order_state','ledger_order_field')
        """)).scalars().all()
    restored = read(1)
    assert restored.json() == visible.json()
    print(f"{route} totals=1->0->1 hidden_detail=404 copies={sorted(copies)}")
    assert not copies
    for response in (visible, restored):
        assert "X-Ledger-Generation" not in response.headers and "X-Ledger-Fallback" not in response.headers
