"""用合同台账 HTTP 接口核对签约业务日和分析精确回执。"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from queue import Queue
from threading import Event
from time import monotonic

import knowledge_qa_support as support
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_contract_link_transfer_contract import (
    CONTRACTS,
    CUSTOMER,
    blocked_sessions,
    contract_link_path,
    contract_pdf,
    contract_records,
)
from test_contract_record_identity import CONTRACT_COLUMNS, contract_clerk, upload_contract
from test_knowledge_library_contract import (
    LIBRARY_PERMISSIONS,
    Member,
    create_space,
    document_url,
    member,
    user_access,
)
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    ROLES,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    login,
    role_payload,
)

from app.core.policy import PermissionContext
from app.modules.knowledge import contract_router
from app.modules.knowledge.contract_projection_service import ContractRecord
from tests.raw_warehouse_support import backend_pid
from tests.test_knowledge_upload_atomicity import short_upload_session
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping


def test_contract_ledger_projects_the_authoritative_signing_day(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "qa-date", "合成合同厂")["id"]
        assert_signing_days(client, token, workspace)


def assert_signing_days(client: TestClient, token: str, workspace: ObjectId) -> None:
    admin = headers(token, workspace)
    mapping = landed_mapping(client, admin, merged=False)
    cases = [
        ("2026-12-10_10:00:00", "2026-12-10_10:00:00", "2026-12-10"),
        ("2026-W50-4_10:00:00", "2026-W50-4_10:00:00", "2026-12-10"),
        ("2026-12-10_16:00:00Z", "2026-12-10_16:00:00Z", "2026-12-11"),
        ("2026-12-10X16:00:00+08:00", "2026-12-10X16:00:00+08:00", "2026-12-10"),
        ("2026-12-09T23:59:00+08:72", "2026-12-09T23:59:00+08:72", "2026-12-09"),
        ("2026-12-10T16:00:00+00:00:01", "2026-12-10T16:00:00+00:00:01", "2026-12-10"),
        ("2026-12-10T16:00:00+00:00:00.500000", "2026-12-10T16:00:00+00:00:00.500000", "2026-12-11"),
        ("2026-12-10T15:59:59.999999Z", "2026-12-10T15:59:59.999999Z", "2026-12-10"),
        ("2026-12-10T16:00:00-01:30:20.1", "2026-12-10T16:00:00-01:30:20.1", "2026-12-11"),
        ("2026-12-10T16:00:00+23:60", None, None),
        ("2026-12-10__10:00:00", None, None),
        ("9999-12-31T20:00:00Z", "9999-12-31T20:00:00Z", None),
        (None, None, None),
    ]
    numbers = [f"HT-DATE-{index:02d}" for index in range(len(cases))]
    batch = land_sheet(client, admin, "contracts", CONTRACT_COLUMNS, [
        (number, "C-01", "direct", raw, 100 + index)
        for index, (number, (raw, _, _)) in enumerate(zip(numbers, cases, strict=True))
    ])
    activate(client, admin, mapping)
    clerk = contract_clerk(client, admin, workspace)
    foreign = create_workspace(client, token, "qa-date-foreign", "合成非授权合同厂")
    assert_status(client.get(CONTRACTS, headers={
        **clerk.auth, "X-Workspace-Id": str(foreign["id"]),
    }, params={"source_batch_id": batch}), 403)

    records = []
    for offset in range(0, len(cases), 4):
        page = client.get(CONTRACTS, headers=clerk.auth, params={
            "source_batch_id": batch, "offset": offset, "limit": 4,
        })
        assert_status(page, 200)
        assert page.headers["X-Total-Count"] == str(len(cases))
        records.extend(page.json())
    assert [item["contract_no"] for item in records] == numbers
    assert len({item["id"] for item in records}) == len(cases)
    assert [item["signed_date"] for item in records] == [original for _, original, _ in cases]
    assert [item["signed_business_date"] for item in records] == [day for _, _, day in cases]

    target = records[2]
    exact = client.get(CONTRACTS, headers=clerk.auth, params={
        "contract_no": target["contract_no"], "record_id": target["id"],
    })
    assert_status(exact, 200)
    assert exact.headers["X-Total-Count"] == "1"
    assert exact.json() == [target]


def test_analysis_receipt_rechecks_both_same_number_documents(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "qa-receipt-docs", "分析资料验收厂")["id"]
        admin = headers(token, workspace)
        mapping = landed_mapping(client, admin, merged=False)
        number = "HT-77"
        for day in ("2026-05-04", "2026-05-05"):
            land_sheet(client, admin, "contracts", CONTRACT_COLUMNS, [(number, "C-01", "direct", day, 400)])
        version = activate(client, admin, mapping)
        target, sibling = contract_records(client, admin, number)

        clerk = contract_clerk(client, admin, workspace)
        department = create_department(client, admin, "分析查阅部")
        role = create_role(client, admin, {
            **role_payload("ALL", permissions=[*LIBRARY_PERMISSIONS, "ontology:mapping:read"]),
            "code": "receipt-reader",
            "name": "分析查阅员",
        })
        reader = member(client, workspace, admin, "qa_receipt_reader", department["id"], role["id"])
        space = create_space(client, admin, "分析原件", [clerk, reader])
        scope = {"scope_type": "USER", "user_grants": [user_access(clerk), user_access(reader)]}
        document_ids = []
        for record, buyer in ((target, CUSTOMER), (sibling, f"{CUSTOMER} 对照")):
            document_id = support.upload_original(
                client, clerk.auth, space, f"{number}.pdf", contract_pdf(number, buyer), **scope,
            )
            support.recognized(client, clerk.auth, document_id)
            document_ids.append(document_id)
            assert_status(client.put(
                contract_link_path(document_id), headers=clerk.auth, json={"record_id": record["id"]},
            ), 200)
        unrelated_id = upload_contract(client, clerk.auth, space, "HT-01", **scope)
        selected_id, revoked_id = document_ids
        (sibling_before,) = client.get(CONTRACTS, headers=reader.auth, params={
            "contract_no": number, "record_id": sibling["id"],
        }).json()
        assert [document["id"] for document in sibling_before["documents"]] == [revoked_id]
        (unrelated,) = contract_records(client, reader.auth, "HT-01")
        assert [document["id"] for document in unrelated["documents"]] == [unrelated_id]
        assert_status(client.put(document_url(revoked_id, "acl"), headers=clerk.auth, json={
            "scope_type": "USER", "user_grants": [user_access(clerk)],
        }), 204)

        params = {"contract_no": number, "record_id": target["id"], "analysis_receipt": "true"}
        response = client.get(CONTRACTS, headers=reader.auth, params=params)
        assert_status(response, 200)
        assert response.headers["X-Total-Count"] == "1"
        assert response.headers["cache-control"] == "private, no-store"
        (row,) = response.json()
        assert row["id"] == target["id"]
        assert row["analysis_receipt"] == {"mapping_version_id": version["id"], "references": [
            {"document_id": selected_id, "record_id": target["id"], "document_version": "签署版"},
        ]}
        assert row["documents"] == []
        assert_status(client.get(sibling_before["documents"][0]["preview_url"], headers=reader.auth), 403, 404)

        assert_status(client.put(document_url(revoked_id, "acl"), headers=clerk.auth, json=scope), 204)
        both = client.get(CONTRACTS, headers=reader.auth, params=params)
        assert_status(both, 200)
        assert both.json()[0]["analysis_receipt"]["references"] == [
            {"document_id": selected_id, "record_id": target["id"], "document_version": "签署版"},
            {"document_id": revoked_id, "record_id": sibling["id"], "document_version": "签署版"},
        ]
        assert_status(client.put(
            contract_link_path(revoked_id), headers=clerk.auth, json={"record_id": unrelated["id"]},
        ), 200)
        moved = client.get(CONTRACTS, headers=reader.auth, params=params)
        assert_status(moved, 200)
        assert moved.json()[0]["analysis_receipt"] == row["analysis_receipt"]
        assert_status(client.get(CONTRACTS, headers=reader.auth, params={"analysis_receipt": "true"}), 422)
        other_number = client.get(CONTRACTS, headers=clerk.auth, params={**params, "contract_no": "HT-01"})
        assert_status(other_number, 200)
        assert other_number.json() == []


def test_analysis_receipt_reports_republished_payment_mapping_with_same_contract(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "qa-receipt-mapping", "分析版本验收厂")["id"]
        admin = headers(token, workspace)
        mapping = landed_mapping(client, admin, merged=False)
        first = activate(client, admin, mapping)
        clerk = contract_clerk(client, admin, workspace)
        (target,) = contract_records(client, clerk.auth, "HT-01")
        revised = deepcopy(mapping)
        land_sheet(
            client, admin, "new_payments", ["payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"],
            [("PAY-02", "INV-01", "HT-01", "2026-05-13", 73)],
        )
        payments = next(binding for binding in revised["bindings"] if binding["object"] == "payments")
        payments["source"]["table_name"] = "raw_new_payments"
        latest = activate(client, admin, revised)
        assert latest["id"] != first["id"]
        params = {"contract_no": "HT-01", "record_id": target["id"]}
        ordinary = client.get(CONTRACTS, headers=clerk.auth, params=params)
        assert_status(ordinary, 200)
        assert ordinary.json() == [target]
        response = client.get(CONTRACTS, headers=clerk.auth, params={**params, "analysis_receipt": "true"})
        assert_status(response, 200)
        assert response.headers["X-Total-Count"] == "1"
        assert response.json() == [{**target, "analysis_receipt": {"mapping_version_id": latest["id"], "references": []}}]


@dataclass
class ReceiptCase:
    app: FastAPI
    client: TestClient
    workspace: ObjectId
    admin: dict[str, str]
    clerk: Member
    reader: Member
    role_id: ObjectId
    role: JsonObject
    document: ObjectId
    params: dict[str, str]

    def revoke(self) -> None:
        assert_status(self.client.put(document_url(self.document, "acl"), headers=self.clerk.auth, json={
            "scope_type": "USER", "user_grants": [user_access(self.clerk)],
        }), 204)


@pytest.fixture
def receipt_case(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[ReceiptCase]:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "qa-receipt-final", "分析末次核验厂")["id"]
        admin = headers(token, workspace)
        activate(client, admin, landed_mapping(client, admin, merged=False))
        (target,) = contract_records(client, admin, "HT-01")
        clerk = contract_clerk(client, admin, workspace)
        department = create_department(client, admin, "末次核对部")
        form = {
            **role_payload("ALL", permissions=[*LIBRARY_PERMISSIONS, "ontology:mapping:read"]),
            "code": "receipt-final-reader",
            "name": "末次核对员",
        }
        role_id = create_role(client, admin, form)["id"]
        reader = member(client, workspace, admin, "qa_receipt_final", department["id"], role_id)
        space = create_space(client, admin, "末次核对原件", [clerk, reader])
        document = upload_contract(
            client, clerk.auth, space, "HT-01", scope_type="USER",
            user_grants=[user_access(clerk), user_access(reader)],
        )
        assert_status(client.put(
            contract_link_path(document), headers=clerk.auth, json={"record_id": target["id"]},
        ), 200)
        params = {"contract_no": "HT-01", "record_id": target["id"], "analysis_receipt": "true"}
        before = client.get(CONTRACTS, headers=reader.auth, params=params)
        assert_status(before, 200)
        assert [ref["document_id"] for ref in before.json()[0]["analysis_receipt"]["references"]] == [document]
        assert isinstance(client.app, FastAPI)
        yield ReceiptCase(client.app, client, workspace, admin, clerk, reader, role_id, form, document, params)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_analysis_receipt_rechecks_acl_committed_after_first_batch(
    isolated_env: dict[str, str], receipt_case: ReceiptCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("需要真实 PostgreSQL 的并行事务")
    case = receipt_case
    original = contract_router._analysis_references
    first_batch, committed = Event(), Event()

    def after_read(
        db: Session, context: PermissionContext, records: list[ContractRecord], *,
        document_ids: set[int] | None = None,
    ):
        references = (
            original(db, context, records) if document_ids is None
            else original(db, context, records, document_ids=document_ids)
        )
        if not first_batch.is_set():
            assert [ref["document_id"] for ref in references] == [case.document]
            first_batch.set()
            assert committed.wait(10), "撤权事务未完成"
        return references

    monkeypatch.setattr(contract_router, "_analysis_references", after_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(case.client.get, CONTRACTS, headers=case.reader.auth, params=case.params)
        try:
            assert first_batch.wait(10)
            case.revoke()
        finally:
            committed.set()
        response = pending.result(timeout=10)
    assert_status(response, 200)
    assert response.json()[0]["analysis_receipt"]["references"] == []


@pytest.mark.slow
@pytest.mark.system_postgres
def test_analysis_receipt_holds_material_locks_through_delivery(
    isolated_env: dict[str, str], receipt_case: ReceiptCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("需要真实 PostgreSQL 的资料行锁和等待图")
    case = receipt_case
    factory = case.app.state.session_factory
    engine = factory.kw["bind"]
    reader_pid, writer_pid = Queue[int](), Queue[int]()
    release = Event()
    original = contract_router.verify_mapping

    def before_delivery(db: Session, context: PermissionContext, version: int) -> None:
        original(db, context, version)
        reader_pid.put(backend_pid(db))
        assert release.wait(10), "回执未获释放"

    def begin_acl_lock(connection, _cursor, statement, _parameters, _context, _many) -> None:
        if "FROM kb_space" in statement and statement.endswith("FOR UPDATE"):
            writer_pid.put(connection.connection.driver_connection.info.backend_pid)

    monkeypatch.setattr(contract_router, "verify_mapping", before_delivery)
    event.listen(engine, "before_cursor_execute", begin_acl_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(case.client.get, CONTRACTS, headers=case.reader.auth, params=case.params)
            try:
                reader = reader_pid.get(timeout=10)
                writer = pool.submit(case.revoke)
                writer_connection = writer_pid.get(timeout=10)
                deadline = monotonic() + 5
                with factory() as observer:
                    while writer_connection not in blocked_sessions(observer, reader, deadline):
                        assert not writer.done(), "回执尚未交付时撤权已经提交，资料锁未串行化"
                        Event().wait(0.03)
            finally:
                release.set()
            response = pending.result(timeout=10)
            writer.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", begin_acl_lock)
    assert_status(response, 200)
    assert [ref["document_id"] for ref in response.json()[0]["analysis_receipt"]["references"]] == [case.document]
    reverse = case.client.get(CONTRACTS, headers=case.reader.auth, params=case.params)
    assert_status(reverse, 200)
    assert reverse.json()[0]["analysis_receipt"]["references"] == []


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize(("change", "empty"), [("logout", False), ("role", False), ("logout", True)])
def test_analysis_receipt_revalidates_session_inside_request(
    isolated_env: dict[str, str], receipt_case: ReceiptCase, monkeypatch: pytest.MonkeyPatch,
    change: str, empty: bool,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("需要真实 PostgreSQL 的并行请求")
    case = receipt_case
    entered, changed = Event(), Event()
    queries = contract_router.ontology_queries

    def before_ledger(db: Session, context: PermissionContext):
        if not entered.is_set():
            entered.set()
            assert changed.wait(10), "会话变更未完成"
        return queries(db, context)

    monkeypatch.setattr(contract_router, "ontology_queries", before_ledger)
    params = {**case.params, "contract_no": "HT-Other"} if empty else case.params
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(case.client.get, CONTRACTS, headers=case.reader.auth, params=params)
        try:
            assert entered.wait(10)
            if change == "logout":
                assert_status(case.client.post(f"{API}/auth/logout", headers=case.reader.auth), 204)
            else:
                form = {**case.role, "permissions": LIBRARY_PERMISSIONS}
                assert_status(case.client.put(f"{ROLES}/{case.role_id}", headers=case.admin, json=form), 200)
        finally:
            changed.set()
        response = pending.result(timeout=10)

    assert_status(response, 401)
    assert response.headers["WWW-Authenticate"] == "Bearer"
    if change == "role":
        token = login(case.client, case.reader.username, EMPLOYEE_PASSWORD)["access_token"]
        assert_status(case.client.get(CONTRACTS, headers=headers(token, case.workspace), params=case.params), 403)


@pytest.mark.parametrize("empty", [False, True])
def test_analysis_receipt_rechecks_session_expiry_before_delivery(
    receipt_case: ReceiptCase, monkeypatch: pytest.MonkeyPatch, empty: bool,
) -> None:
    case = receipt_case
    short, expire = short_upload_session(case.app, case.reader.auth, monkeypatch)
    queries = contract_router.ontology_queries

    def before_ledger(db: Session, context: PermissionContext):
        expire()
        return queries(db, context)

    monkeypatch.setattr(contract_router, "ontology_queries", before_ledger)
    params = {**case.params, "contract_no": "HT-Other"} if empty else case.params
    response = case.client.get(CONTRACTS, headers=short, params=params)
    assert_status(response, 401)
    assert response.headers["WWW-Authenticate"] == "Bearer"
