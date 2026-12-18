"""通过正式 MCP 提案和 Web 确认验证业务与草案的提交边界。"""

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_mcp_fde_contract import DRAFT_SCENARIOS, DRAFTS, audit, read
from test_mcp_fde_lifecycle import case, local_model, submit_proposal  # noqa: F401

from app.modules.mcp_server.models import GovernanceDraft
from tests.test_mcp_enterprise_contract import Case
from tests.test_system_contract import assert_status


class SimulatedCommitFailure(RuntimeError):
    pass


@pytest.mark.parametrize("operation", DRAFT_SCENARIOS)
def test_review_stages_business_and_audit_before_a_single_commit(
    request: pytest.FixtureRequest, operation: str
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    scenario = DRAFT_SCENARIOS[operation](scenario_case)
    original = scenario.current()
    proposal = submit_proposal(scenario_case, operation, scenario.arguments)
    draft_id = proposal["id"]
    path = f"{DRAFTS}/{draft_id}"
    before_audit = {row["id"] for row in audit(scenario_case)}
    commits = 0
    fail_commit = True

    def observe(db: Session) -> None:
        nonlocal commits
        if not any(
            isinstance(row, GovernanceDraft) and row.id == draft_id and row.status == "CONFIRMED"
            for row in db.identity_map.values()
        ):
            return
        if fail_commit:
            raise SimulatedCommitFailure
        commits += 1

    event.listen(Session, "before_commit", observe)
    try:
        with pytest.raises(SimulatedCommitFailure):
            scenario_case.client.post(f"{path}/confirm", headers=scenario_case.admin)
        assert read(scenario_case.client, scenario_case.admin, path)["status"] == "PENDING"
        assert scenario.current() == original
        assert not any(
            row["id"] not in before_audit
            and row["action"] in {scenario.business_action, "mcp.fde.draft.confirm"}
            for row in audit(scenario_case)
        )

        fail_commit = False
        assert_status(
            scenario_case.client.post(f"{path}/confirm", headers=scenario_case.admin), 200
        )
        assert commits == 1
        assert read(scenario_case.client, scenario_case.admin, path)["status"] == "CONFIRMED"
        scenario.check_effect()
    finally:
        event.remove(Session, "before_commit", observe)
