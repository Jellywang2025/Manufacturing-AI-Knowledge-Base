"""AC-03 的实际 S1/S2 判定与合成历史对照。"""

import pytest

from tests.test_06b_im_security_contract import IM, App, workspace
from tests.test_06b_im_security_contract import app as _protected_app
from tests.test_system_contract import assert_status

im_app = _protected_app


@pytest.mark.parametrize("mode", ["replay", "shadow"])
def test_ac03_reports_expert_groups_and_uses_live_submission_guards(im_app: App, mode: str) -> None:
    app = im_app
    site = workspace(app, "im-golden-source")
    response = app.client.post(f"{IM}/replay", headers=app.auth(site), json={"mode": mode})
    assert_status(response, 200)
    summary = response.json()
    assert (
        summary["total"] >= 30 and len(summary["groups"]) == 4 and summary["agreement_rate"] >= 0.9
    )
    assert (
        summary["false_triggers"]
        == summary["duplicate_executions"]
        == summary["stale_executions"]
        == 0
    )
    report = app.client.get(f"{IM}/history/{summary['report_id']}", headers=app.auth(site))
    assert_status(report, 200)
    detail = report.json()["detail"]
    assert detail["mode"] == mode
    rows = detail["cases"]
    assert rows["RC-2801"]["simulation_accepted"] == 1
    assert rows["RC-2801"]["blocked"] == {"already_processed": 2}
    assert rows["RC-2802"]["blocked"] == {"stale": 2}
    assert rows["CM-2907"]["blocked"] == {"stale": 2}
    assert rows["RC-2805"]["direction"] == "hold"
    assert rows["CM-3007"]["group"] == "人工首日拿全数据"
