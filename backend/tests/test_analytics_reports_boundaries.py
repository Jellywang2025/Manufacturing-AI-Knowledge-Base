from test_analytics_playbook_contract import (
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    RESTRICTED_NOTICE,
    PlaybookCase,
    no_material,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import save_run
from test_knowledge_library_contract import document_url

from tests.test_analytics_overview_contract import checked, read
from tests.test_system_contract import ObjectId


def test_shared_snapshot_rechecks_document_access_on_read_and_export(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    path, run = save_run(case)
    private_id = case.documents["private"].id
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

    set_readers(case.chair.id, case.employee.id)
    employee = read(client, case.employee.auth, path)["snapshot"]
    assert PRIVATE_AMOUNT in str(employee["evidence"])
    set_readers(case.chair.id)
    for url in (path, f"{path}/export?format=json"):
        response = client.get(url, headers=case.employee.auth)
        checked(response, 200)
        no_material(response.text, PRIVATE_FILE, PRIVATE_AMOUNT)
        snapshot = response.json()["snapshot"]
        assert snapshot["evidence_notice"] == RESTRICTED_NOTICE
        assert snapshot["generated_at"] == run["generated_at"]
    assert read(client, case.chair.auth, path)["snapshot"] == owner_snapshot
