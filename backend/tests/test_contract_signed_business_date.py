"""用合同台账 HTTP 接口核对已授权记录的签约业务日。"""

from fastapi.testclient import TestClient
from test_contract_link_transfer_contract import CONTRACTS
from test_contract_record_identity import CONTRACT_COLUMNS, contract_clerk
from test_system_contract import (
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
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
