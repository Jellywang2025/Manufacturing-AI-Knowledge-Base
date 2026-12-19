from datetime import timedelta
from json import dumps, loads

from test_analytics_playbook_contract import (
    COLLECTION,
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    RESTRICTED_NOTICE,
    PlaybookCase,
    no_material,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import save_run
from test_knowledge_library_contract import document_url

from tests.test_analytics_overview_contract import OVERVIEW, Account, checked, read, read_list
from tests.test_system_contract import API, ObjectId, role_payload


def test_shared_snapshot_rechecks_document_access_on_read_and_export(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    private_id = case.documents["private"].id
    baseline = run_analysis(case, case.chair, COLLECTION)
    payload = loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"]
    offered = loads(payload)
    private_index = next(
        index for index, item in enumerate(baseline["evidence"]) if item.get("document_id") == private_id
    )
    public_index = next(
        index for index, item in enumerate(baseline["evidence"])
        if item.get("document_id") == case.documents["public"].id
    )
    pool = next(item for item in offered["归因候选"] if private_index in item["evidence_indices"])
    trusted_row = pool["row_index"]
    row = next(item for item in offered["rows"] if item["row_index"] == trusted_row)
    assert row["number"] == "HT-88"
    private_source = next(item for item in offered["合同依据"] if item["依据序号"] == private_index)
    assert private_source["合同号"] == "HT-88"
    case.traffic.answer = dumps(
        {"row_index": trusted_row, "evidence_indices": [private_index, public_index], "action_index": 2}
    )
    path, run = save_run(case)
    report_urls = (path, f"{path}/export?format=json")
    assert run["attribution"] == {
        "row_index": trusted_row,
        "reason": pool["reason"],
        "evidence_indices": [private_index, public_index],
    }
    assert run["narrative"] == offered["跟进动作"][2]
    case.traffic.answer = dumps(
        {"row_index": trusted_row, "evidence_indices": [99999], "action_index": 2}
    )
    invalid = run_analysis(case, case.chair, COLLECTION)
    assert invalid["attribution"] == baseline["attribution"]
    assert invalid["narrative"] != offered["跟进动作"][2]
    owner_snapshot = read(client, case.chair.auth, path)["snapshot"]
    checked(
        client.post(
            f"{path}/share",
            headers=case.chair.auth,
            json={
                "user_ids": [case.employee.id],
                "acknowledge_restricted": True,
            },
        ),
        204,
    )

    def set_readers(*readers: ObjectId) -> None:
        checked(
            client.put(
                document_url(private_id, "acl"),
                headers=case.chair.auth,
                json={
                    "scope_type": "USER",
                    "allow_download": False,
                    "user_grants": [{"user_id": reader, "access": "READ"} for reader in readers],
                },
            ),
            204,
        )

    def change_scope_and_sign_in(account: Account, data_scope: str) -> dict[str, str]:
        (role_id,) = read(client, account.auth, f"{API}/auth/me")["role_ids"]
        (role,) = [
            item
            for item in read_list(client, case.admin, f"{API}/system/roles")
            if item["id"] == role_id
        ]
        form = role_payload(data_scope, permissions=role["permissions"])
        checked(
            client.put(
                f"{API}/system/roles/{role_id}",
                headers=case.admin,
                json={**form, "code": role["code"], "name": role["name"]},
            ),
            200,
        )
        for url in report_urls:
            checked(client.get(url, headers=account.auth), 401)
        auth = account.sign_in(client)
        profile = read(client, auth, f"{API}/auth/me")
        assert (profile["user_id"], profile["workspace_id"], profile["data_scope"]) == (
            account.id, account.workspace, data_scope,
        )
        return auth

    set_readers(case.chair.id, case.employee.id)
    for url in report_urls:
        limited = read(client, case.employee.auth, url)
        assert limited["snapshot"] is None
        assert "超出当前可查范围" in limited["data_notice"]
    employee_auth = change_scope_and_sign_in(case.employee, "ALL")
    for url in report_urls:
        employee = read(client, employee_auth, url)["snapshot"]
        assert PRIVATE_AMOUNT in str(employee["evidence"])
    set_readers(case.chair.id)
    for url in report_urls:
        response = client.get(url, headers=employee_auth)
        checked(response, 200)
        no_material(response.text, PRIVATE_FILE, PRIVATE_AMOUNT)
        snapshot = response.json()["snapshot"]
        assert snapshot["evidence_notice"] == RESTRICTED_NOTICE
        assert snapshot["generated_at"] == run["generated_at"]
        (retained_index,) = snapshot["attribution"]["evidence_indices"]
        assert snapshot["evidence"][retained_index]["document_id"] == case.documents["public"].id
    assert read(client, case.chair.auth, path)["snapshot"] == owner_snapshot
    chair_auth = change_scope_and_sign_in(case.chair, "SELF_ONLY")
    for url in report_urls:
        assert read(client, chair_auth, url)["snapshot"] is None
    checked(
        client.post(
            f"{API}/analysis/reports",
            headers=chair_auth,
            json={
                "analysis_id": run["analysis_id"],
                "title": "缩权后重新留档",
            },
        ),
        403,
    )
    checked(
        client.post(
            f"{path}/share",
            headers=chair_auth,
            json={"user_ids": [case.employee.id], "acknowledge_restricted": True},
        ),
        403,
    )


def test_report_snapshots_the_actual_settlement_revision_without_sending_its_note(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    target = f"{OVERVIEW}/receivables/{case.contract_record}/supplement"
    first = "已核对独立结算凭据的合成说明"
    second = "再次核对后记录的合成说明"

    def supplement(note: str, amount: str) -> None:
        checked(
            client.put(
                target,
                headers=auth,
                json={
                    "payment_node": "验收后付款",
                    "due_date": (case.today - timedelta(days=1)).isoformat(),
                    "confirmed_amount": amount,
                    "explanation": note,
                },
            ),
            204,
        )

    supplement(first, "1200")
    revision = next(
        item for item in read_list(client, auth, f"{target}/history") if item["version"] == 1
    )
    before_model = len(case.traffic.prompts)
    path, run = save_run(case)
    revision_evidence = [item for item in run["evidence"] if item.get("kind") == "settlement"]
    (anchor,) = revision_evidence
    assert anchor["revision_id"] == revision["id"]
    assert anchor["version"] == 1 and anchor["record_id"] == case.contract_record
    assert anchor["explanation"] == first
    assert first not in "\n".join(case.traffic.prompts[before_model:])
    supplement(second, "1250")
    stored = read(client, auth, f"{path}/export?format=json")["snapshot"]
    assert [
        item for item in stored["evidence"] if item.get("kind") == "settlement"
    ] == revision_evidence
    assert second not in str(stored)
