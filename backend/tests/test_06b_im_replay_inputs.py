"""AC-03 的实际 S1/S2 判定与合成历史对照。"""

import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.decision_ports import RiskFacts, RuleResult
from tests.test_06b_im_security_contract import IM, App, workspace
from tests.test_06b_im_security_contract import app as _protected_app
from tests.test_system_contract import assert_status

im_app = _protected_app


@pytest.mark.parametrize("mode", ["replay", "shadow"])
def test_ac03_reports_expert_groups_and_uses_live_submission_guards(im_app: App, mode: str, tmp_path: Path) -> None:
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
    (tmp_path / f"hitl-{mode}.json").write_text(
        json.dumps({"summary": summary, "detail": detail}, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    assert detail["mode"] == mode
    rows = detail["cases"]
    assert rows["RC-2801"]["simulation_accepted"] == 1
    assert rows["RC-2801"]["blocked"] == {"already_processed": 2}
    assert rows["RC-2802"]["blocked"] == {"stale": 2}
    assert rows["CM-2907"]["blocked"] == {"stale": 2}
    assert rows["RC-2805"]["direction"] == "hold"
    assert rows["CM-3007"]["group"] == "人工首日拿全数据"
    assert all(
        len(detail["dataset"][artifact]) == 64
        for artifact in ("observations_sha256", "expert_sha256")
    )
    assert rows["RC-2801"]["first_rule"]["source"] == "industry"


def test_ac03_replay_blocks_rule_version_change_without_fact_change(im_app: App) -> None:
    site = workspace(im_app, "im-golden-rule-versions")
    baseline = im_app.app.state.rule_assets

    class VersionChange:
        def evaluate(self, db: Session, facts: RiskFacts, *, now: datetime) -> RuleResult:
            if facts.object_id == "RC-2801":
                return RuleResult(
                    "factory", True, "high", asset_id=42, version=1 if now.hour == 1 else 2
                )
            return baseline.evaluate(db, facts, now=now)

    im_app.app.state.rule_assets = VersionChange()
    reply = im_app.client.post(f"{IM}/replay", headers=im_app.auth(site), json={"mode": "replay"})
    assert_status(reply, 200)
    assert reply.json()["stale_executions"] == 0
    record = im_app.client.get(
        f"{IM}/history/{reply.json()['report_id']}", headers=im_app.auth(site)
    )
    assert_status(record, 200)
    result = record.json()["detail"]["cases"]["RC-2801"]
    assert result["simulation_accepted"] == 0 and result["blocked"] == {"stale": 3}
    assert result["first_rule"]["version"] == 1 and result["submit_rule"]["version"] == 2
