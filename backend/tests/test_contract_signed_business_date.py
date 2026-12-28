"""用合同台账 HTTP 接口核对签约业务日和分析精确回执。"""

from copy import deepcopy

import knowledge_qa_support as support
from fastapi.testclient import TestClient
from test_contract_link_transfer_contract import (
    CONTRACTS,
    CUSTOMER,
    contract_link_path,
    contract_pdf,
    contract_records,
)
from test_contract_record_identity import CONTRACT_COLUMNS, contract_clerk, upload_contract
from test_knowledge_library_contract import (
    LIBRARY_PERMISSIONS,
    create_space,
    document_url,
    member,
    user_access,
)
from test_system_contract import (
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)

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
