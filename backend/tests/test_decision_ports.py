"""三种处置入口必须遵守同一动作约束。"""

import pytest
from pydantic import ValidationError

from app.decision_ports import DecisionCommand


@pytest.mark.parametrize("fields", [
    {"action": "approve"},
    {"action": "reject", "reason": "回款已登记"},
    {"action": "exception", "expires_on": "2027-03-17", "propose_rule": True},
    {"action": "transfer", "target_user_id": 9},
    {"action": "snooze", "remind_at": "2027-03-01T08:00:00+08:00"},
])
def test_decision_actions(fields):
    command = DecisionCommand.model_validate({"version": 1, "fact_version": "r1", **fields})
    assert command.model_dump(mode="json", exclude_unset=True) == {
        "version": 1, "fact_version": "r1", **fields,
    }


@pytest.mark.parametrize("fields", [
    {"action": "approve", "user_id": 8},
    {"action": "approve", "target_user_id": 8},
    {"action": "approve", "propose_rule": True},
    {"action": "reject", "reason": "   "},
    {"action": "exception"},
    {"action": "exception", "expires_on": "2027-03-17", "propose_rule": "true"},
    {"action": "transfer"},
    {"action": "snooze", "remind_at": "2027-03-01T08:00:00"},
    {"action": "approve", "fact_version": " "},
])
def test_invalid_decision_parameters(fields):
    with pytest.raises(ValidationError):
        DecisionCommand.model_validate({"version": 1, "fact_version": "r1", **fields})
