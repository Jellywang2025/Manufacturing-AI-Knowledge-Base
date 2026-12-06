"""确认后端正式入口的草案冲突与并发效果。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import test_mcp_fde_contract as contract
from test_mcp_enterprise_contract import Case, serve_http

from tests.test_system_contract import assert_status

case = contract.case
local_model = contract.local_model


def publish_mapping_proposal(case: Case, arguments: contract.JsonObject) -> contract.JsonObject:
    token = contract.issue_fde(case)

    async def submit(origin: str) -> contract.JsonObject:
        async with contract.fde_session(origin, token) as session:
            return await contract.direct(session, contract.DRAFT_TOOLS["mapping"], arguments)

    with serve_http() as origin:
        return asyncio.run(submit(origin))


def test_mapping_draft_cannot_replace_a_mapping_activated_after_submission(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    draft = publish_mapping_proposal(case, scenario.arguments)
    activation = f"{contract.MAPPINGS}/versions"
    updated = case.client.post(activation, headers=case.admin, json=scenario.arguments["mapping"])
    assert_status(updated, 201)
    expected = scenario.current()

    detail_path = f"{contract.DRAFTS}/{draft['id']}"
    assert_status(case.client.post(f"{detail_path}/confirm", headers=case.admin), 409)
    assert contract.read(case.client, case.admin, detail_path)["status"] == "PENDING"
    assert scenario.current() == expected


def test_parallel_web_confirmations_apply_one_mapping_version(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    draft = publish_mapping_proposal(case, scenario.arguments)
    detail_path = f"{contract.DRAFTS}/{draft['id']}"

    def confirm() -> int:
        return case.client.post(f"{detail_path}/confirm", headers=case.admin).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(confirm)
        second = workers.submit(confirm)
        responses = (first.result(), second.result())

    assert 200 in responses and set(responses) <= {200, 409}
    assert contract.read(case.client, case.admin, detail_path)["status"] == "CONFIRMED"
    scenario.check_effect()
    assert (
        len(
            [
                row
                for row in contract.audit(case)
                if row["action"] == "mcp.fde.draft.confirm" and row["resource_id"] == draft["id"]
            ]
        )
        == 1
    )
