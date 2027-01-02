"""真实应用接线，断言仅合同、原单和款票关联的订单进入重评队列。"""

from collections.abc import Iterator

import pytest
from sqlalchemy import select

from app.infra.worker_queue import Task
from app.modules.system.service import invalidate_users
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_spec07_margin_protected import DIRECTOR, EXPEDITE, MISSING, Huaxing, create_huaxing


@pytest.fixture
def factory_case(
    prepared_admin_client: PreparedAdminClient, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Huaxing]:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with prepared_admin_client() as (client, token):
        yield create_huaxing(client, token, "hx-events")


def pending(case: Huaxing) -> list[str]:
    with case.sessions() as db:
        return [entry["order_no"] for entry in db.scalars(select(Task.payload).where(
            Task.workspace_id == case.workspace, Task.kind == "margin_recheck",
        ).order_by(Task.id))]


def test_invoices_and_payments_emit_only_affected_order_keys(factory_case: Huaxing) -> None:
    case = factory_case
    assert pending(case) == []
    day = case.seed["business_date"]
    land_sheet(case.client, case.admin, "invoices", [
        "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount",
    ], [("ROLL-1", "HX-HT-CASH-A", EXPEDITE, day, "100.00"),
        ("ROLL-2", "HX-HT-CASH-A", EXPEDITE, day, "200.00")])
    assert pending(case) == [EXPEDITE]
    land_sheet(case.client, case.admin, "payments", [
        "payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount",
    ], [("P-1", "ROLL-1", "HX-HT-CASH-A", day, "100.00")])
    assert pending(case) == [EXPEDITE, EXPEDITE]
    # 重号改变原发票唯一性，两端的原单都必须重新裁决。
    land_sheet(case.client, case.admin, "invoices", [
        "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount",
    ], [("ROLL-2", "HX-HT-CASH-B", MISSING, day, "200.00")])
    assert pending(case) == [EXPEDITE, EXPEDITE, EXPEDITE, MISSING]


def test_permission_change_and_queue_share_commit_and_savepoint(factory_case: Huaxing) -> None:
    case = factory_case
    actor = case.account(DIRECTOR)["user_id"]
    with case.sessions.begin() as db:
        saved = db.begin_nested()
        invalidate_users(db, {actor})
        saved.rollback()
    assert pending(case) == []
    with case.sessions.begin() as db:
        invalidate_users(db, {actor})
    assert pending(case) == [EXPEDITE]
