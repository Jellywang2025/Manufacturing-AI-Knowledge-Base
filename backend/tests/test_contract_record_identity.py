"""用生效落仓台账核对合同身份及关联后的重新定位。"""

from copy import deepcopy

import knowledge_qa_support as support
from fastapi.testclient import TestClient
from test_contract_link_transfer_contract import (
    CUSTOMER,
    contract_link_path,
    contract_pdf,
    contract_records,
    linked_document,
)
from test_knowledge_library_contract import (
    LIBRARY_PERMISSIONS,
    Library,
    Member,
    create_space,
    document_url,
    member,
    user_access,
)
from test_system_contract import (
    AUDIT_LOGS,
    JsonObject,
    ObjectId,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)

from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, landed_mapping

qa_library = support.qa_library
CONTRACT_COLUMNS = ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"]


def upload_contract(
    client: TestClient, auth: dict[str, str], space: ObjectId, number: str, **scope: object
) -> ObjectId:
    document_id = support.upload_original(
        client,
        auth,
        space,
        f"{number}.pdf",
        contract_pdf(number, CUSTOMER),
        allow_download=False,
        **scope,
    )
    support.recognized(client, auth, document_id)
    return document_id


def assert_pending(link: JsonObject) -> None:
    assert link["status"] == "NEEDS_REVIEW"
    assert link["record_id"] is None and link.get("contract_no") is None


def contract_clerk(client: TestClient, admin: dict[str, str], workspace: ObjectId) -> Member:
    department = create_department(client, admin, "合同经办部")
    role = create_role(
        client,
        admin,
        role_payload(
            "ALL", permissions=[*LIBRARY_PERMISSIONS, "ontology:mapping:read", "knowledge:manage"]
        ),
    )
    return member(client, workspace, admin, "qa_identity_clerk", department["id"], role["id"])


def test_ac06_same_batch_contracts_use_effective_mapped_business_values(
    qa_library: Library,
) -> None:
    client, token, workspace = qa_library
    admin = headers(token, workspace)
    mapping = landed_mapping(client, admin, merged=False)
    batch = land_sheet(
        client,
        admin,
        "contracts",
        CONTRACT_COLUMNS,
        [
            ("HT-77", "C-01", "direct", "2026-05-02", 200),
            ("HT-77", "C-01", "direct", "2026-05-03", 300),
            ("HT-66", "C-01", "direct", "2026-05-02", 200),
            ("HT-66", "C-01", "direct", "2026-05-02", 200),
            ("HT-00", "C-01", "direct", None, 0),
            ("HT-02", "C-01", "direct", "2026-05-06", "0E-29"),
            ("HT-10", "C-01", "direct", "无效日期", "无有效金额"),
            ("HT-20", "C-01", "direct", "2026-05-06", "1234567890123.450000"),
            ("HT-21", "C-01", "direct", " 2026-05-06 ", " 123.450000 "),
        ],
    )
    activate(client, admin, mapping)
    clerk = contract_clerk(client, admin, workspace)
    auth = clerk.auth
    space = create_space(client, admin, "同批合同核对", [clerk])
    scope = {"scope_type": "USER", "user_grants": [user_access(clerk)]}
    document_id = upload_contract(client, auth, space, "HT-77", **scope)
    assert_pending(linked_document(client, auth, document_id))

    candidates = contract_records(client, auth, "HT-77")
    assert len({record["id"] for record in candidates}) == 2
    assert {(record["source_batch_id"], record["source_record_no"]) for record in candidates} == {
        (batch, "HT-77")
    }
    by_date = {record["signed_date"]: record for record in candidates}
    assert {date: row["contract_amount"] for date, row in by_date.items()} == {
        "2026-05-02": "200",
        "2026-05-03": "300",
    }
    selected = by_date["2026-05-03"]
    save = client.put(
        contract_link_path(document_id), headers=auth, json={"record_id": selected["id"]}
    )
    assert_status(save, 200)
    assert save.json() == {"status": "LINKED", "record_id": selected["id"], "contract_no": "HT-77"}
    assert linked_document(client, auth, document_id) == save.json()
    reopened = {record["id"]: record for record in contract_records(client, auth, "HT-77")}
    assert [original["id"] for original in reopened[selected["id"]]["documents"]] == [document_id]
    assert not reopened[by_date["2026-05-02"]["id"]]["documents"]

    for number, signed_date, amount in (
        ("HT-00", None, "0"),
        ("HT-02", "2026-05-06", "0E-29"),
        ("HT-10", None, None),
        ("HT-20", "2026-05-06", "1234567890123.450000"),
        ("HT-21", " 2026-05-06 ", " 123.450000 "),
    ):
        (record,) = contract_records(client, auth, number)
        assert (record["signed_date"], record["contract_amount"]) == (signed_date, amount)

    identical_id = upload_contract(client, auth, space, "HT-66", **scope)
    identical = contract_records(client, auth, "HT-66")
    assert len({record["id"] for record in identical}) == 2
    for record in identical:
        assert_status(
            client.put(
                contract_link_path(identical_id), headers=auth, json={"record_id": record["id"]}
            ),
            422,
        )
    assert_pending(linked_document(client, auth, identical_id))


def test_ac06_reopen_contract_resolves_exact_current_authorized_record(qa_library: Library) -> None:
    client, token, workspace = qa_library
    admin = headers(token, workspace)
    mapping = landed_mapping(client, admin, merged=False)
    first = land_sheet(
        client,
        admin,
        "contracts",
        CONTRACT_COLUMNS,
        [("HT-88", "C-01", "direct", "2026-05-04", 400)],
    )
    second = land_sheet(
        client,
        admin,
        "contracts",
        CONTRACT_COLUMNS,
        [("HT-88", "C-01", "direct", "2026-05-05", 500)],
    )
    initial = activate(client, admin, mapping)
    (unique,) = contract_records(client, admin, "HT-01")
    rows = {
        record["source_batch_id"]: record for record in contract_records(client, admin, "HT-88")
    }
    assert rows.keys() == {first, second}
    target = rows[second]

    clerk = contract_clerk(client, admin, workspace)
    department = create_department(client, admin, "合同查阅部")
    role = create_role(
        client,
        admin,
        {
            **role_payload("ALL", permissions=[*LIBRARY_PERMISSIONS, "ontology:mapping:read"]),
            "code": "identity-reader",
            "name": "合同查阅员",
        },
    )
    reader = member(client, workspace, admin, "qa_identity_reader", department["id"], role["id"])
    space = create_space(client, admin, "重开合同", [clerk, reader])
    scope = {"scope_type": "USER", "user_grants": [user_access(clerk), user_access(reader)]}
    auto_id = upload_contract(client, clerk.auth, space, "HT-01", **scope)
    manual_id = upload_contract(client, clerk.auth, space, "HT-88", **scope)
    assert_pending(linked_document(client, reader.auth, manual_id))
    expected = {"status": "LINKED", "record_id": target["id"], "contract_no": "HT-88"}
    for _ in range(2):
        saved = client.put(
            contract_link_path(manual_id), headers=clerk.auth, json={"record_id": target["id"]}
        )
        assert_status(saved, 200)
        # 自动关联与已经提交的人工关联都可从独立读取重新定位。
        reopened = linked_document(client, reader.auth, manual_id)
        assert reopened["record_id"] == target["id"]
        assert reopened == expected
        assert saved.json() == expected
    automatic = linked_document(client, reader.auth, auto_id)
    assert automatic == {"status": "LINKED", "record_id": unique["id"], "contract_no": "HT-01"}

    refreshed = contract_records(client, reader.auth, expected["contract_no"])
    (matched,) = [record for record in refreshed if record["id"] == expected["record_id"]]
    assert [original["id"] for original in matched["documents"]] == [manual_id]
    assert all(not row["documents"] for row in refreshed if row["id"] != matched["id"])
    (original,) = matched["documents"]
    preview = client.get(original["preview_url"], headers=reader.auth, follow_redirects=False)
    assert_status(preview, 200)
    assert (
        preview.headers["content-type"].startswith("image/png")
        and "location" not in preview.headers
    )
    assert_status(
        client.put(
            document_url(manual_id, "acl"),
            headers=clerk.auth,
            json={"scope_type": "USER", "user_grants": [user_access(clerk)]},
        ),
        204,
    )
    assert_status(client.get(contract_link_path(manual_id), headers=reader.auth), 403, 404)
    assert_status(client.get(original["preview_url"], headers=reader.auth), 403, 404)
    assert all(not row["documents"] for row in contract_records(client, reader.auth, "HT-88"))

    other = create_workspace(client, token, "contract-identity-other", "其他企业")
    other_admin = headers(token, other["id"])
    assert contract_records(client, other_admin, "HT-88") == []
    assert_status(client.get(contract_link_path(manual_id), headers=other_admin), 403, 404)

    revised = deepcopy(mapping)
    binding = next(binding for binding in revised["bindings"] if binding["object"] == "contracts")
    del binding["fields"]["signed_date"]
    assert activate(client, admin, revised)["id"] != initial["id"]
    assert_pending(linked_document(client, clerk.auth, manual_id))
    current = contract_records(client, clerk.auth, "HT-88")
    assert {row["source_batch_id"] for row in current} == {first, second}
    assert all(
        row["signed_date"] is None and row["id"] != expected["record_id"] and not row["documents"]
        for row in current
    )
    (current_unique,) = contract_records(client, clerk.auth, "HT-01")
    assert linked_document(client, clerk.auth, auto_id) == {
        "status": "LINKED",
        "record_id": current_unique["id"],
        "contract_no": "HT-01",
    }


def test_ac06_changing_source_columns_cannot_reuse_another_rows_link(qa_library: Library) -> None:
    client, token, workspace = qa_library
    admin = headers(token, workspace)
    mapping = landed_mapping(client, admin, merged=False)
    land_sheet(
        client,
        admin,
        "contracts",
        [*CONTRACT_COLUMNS, "other_signed_date"],
        [
            ("HT-78", "C-01", "direct", "2026-05-02", 200, "2026-05-03"),
            ("HT-78", "C-01", "direct", "2026-05-03", 200, "2026-05-02"),
            ("HT-79", "C-01", "direct", "2026-05-06", 600, "2026-05-06"),
        ],
    )
    published = activate(client, admin, mapping)
    assert published["draft"] == mapping
    historical = client.get(f"{MAPPINGS}/versions/{published['id']}", headers=admin)
    assert_status(historical, 200)
    assert historical.json()["draft"] == mapping
    assert historical.json()["yaml"] == published["yaml"]
    assert "_contract_history" not in published["yaml"]
    assert_status(
        client.post(
            f"{MAPPINGS}/versions", headers=admin, json={**mapping, "_contract_history": {}}
        ),
        422,
    )
    mapping = historical.json()["draft"]
    # A 生效时这批还不存在，但在其结束前完成落仓并发出了旧式标识。
    land_sheet(
        client,
        admin,
        "contracts",
        [*CONTRACT_COLUMNS, "other_signed_date"],
        [
            ("HT-80", "C-01", "direct", "2026-05-02", 400, "2026-05-03"),
            ("HT-80", "C-01", "direct", "2026-05-03", 400, "2026-05-02"),
        ],
    )
    clerk = contract_clerk(client, admin, workspace)
    auth = clerk.auth
    space = create_space(client, admin, "列变更合同核对", [clerk])
    scope = {"scope_type": "USER", "user_grants": [user_access(clerk)]}
    document_id = upload_contract(client, auth, space, "HT-78", **scope)
    rollback_doc = upload_contract(client, auth, space, "HT-78", **scope)
    unchanged_doc = upload_contract(client, auth, space, "HT-79", **scope)
    path = contract_link_path(document_id)
    old_rows = {row["signed_date"]: row for row in contract_records(client, auth, "HT-78")}
    late_ids = {row["id"] for row in contract_records(client, auth, "HT-80")}
    assert len(late_ids) == 2
    selected = old_rows["2026-05-02"]
    response = client.put(path, headers=auth, json={"record_id": selected["id"]})
    assert_status(response, 200)
    assert linked_document(client, auth, document_id)["record_id"] == selected["id"]
    rollback_path = contract_link_path(rollback_doc)
    old_for_rollback = client.put(rollback_path, headers=auth, json={"record_id": selected["id"]})
    assert_status(old_for_rollback, 200)
    (unchanged,) = contract_records(client, auth, "HT-79")
    unchanged_path = contract_link_path(unchanged_doc)
    preserved = client.put(unchanged_path, headers=auth, json={"record_id": unchanged["id"]})
    assert_status(preserved, 200)

    contract_binding = next(
        binding for binding in mapping["bindings"] if binding["object"] == "contracts"
    )
    contract_binding["fields"]["signed_date"] = "other_signed_date"
    activate(client, admin, mapping)
    assert late_ids.isdisjoint(row["id"] for row in contract_records(client, auth, "HT-80"))
    assert_pending(linked_document(client, auth, document_id))
    assert all(not row["documents"] for row in contract_records(client, auth, "HT-78"))
    stale = client.put(path, headers=auth, json={"record_id": selected["id"]})
    assert_status(stale, 422)
    assert "重新查询" in stale.json()["detail"]
    assert_pending(linked_document(client, auth, document_id))
    assert all(not row["documents"] for row in contract_records(client, auth, "HT-78"))

    current = {row["signed_date"]: row for row in contract_records(client, auth, "HT-78")}
    assert {row["id"] for row in old_rows.values()}.isdisjoint(
        row["id"] for row in current.values()
    )
    current_id = current["2026-05-03"]["id"]
    expected = {"status": "LINKED", "record_id": current_id, "contract_no": "HT-78"}
    for _ in range(2):
        response = client.put(path, headers=auth, json={"record_id": current_id})
        assert_status(response, 200)
        assert response.json() == expected
        assert linked_document(client, auth, document_id) == expected
    # 重新发布同一份列映射时，已经核对的这条和一直无冲突的旧关联仍可重开。
    activate(client, admin, mapping)
    assert linked_document(client, auth, document_id) == expected
    linked = {row["signed_date"]: row for row in contract_records(client, auth, "HT-78")}
    assert linked["2026-05-03"]["id"] == current_id
    assert [item["id"] for item in linked["2026-05-03"]["documents"]] == [document_id]
    assert not linked["2026-05-02"]["documents"]
    assert linked_document(client, auth, unchanged_doc) == preserved.json()
    (same_row,) = contract_records(client, auth, "HT-79")
    assert same_row["id"] == unchanged["id"]
    assert [item["id"] for item in same_row["documents"]] == [unchanged_doc]
    audit = client.get(AUDIT_LOGS, headers=admin)
    assert_status(audit, 200)
    confirmations = [
        entry
        for entry in audit.json()
        if entry["action"] == "knowledge.contract.confirm" and entry["resource_id"] == document_id
    ]
    assert len(confirmations) == 2

    # 还原原列后，原标识仍应指向从未确认到其他行的资料。
    contract_binding["fields"]["signed_date"] = "signed_date"
    activate(client, admin, mapping)
    assert linked_document(client, auth, rollback_doc) == old_for_rollback.json()
    assert {row["id"] for row in contract_records(client, auth, "HT-80")} == late_ids
    restored = {row["signed_date"]: row for row in contract_records(client, auth, "HT-78")}
    assert [item["id"] for item in restored["2026-05-02"]["documents"]] == [rollback_doc]
    assert not restored["2026-05-03"]["documents"]
    assert_status(client.put(rollback_path, headers=auth, json={"record_id": selected["id"]}), 200)
