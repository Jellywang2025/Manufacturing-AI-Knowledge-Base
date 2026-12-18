"""组织停用后，不得继续把失去确认权限的人指定为裁决负责人。"""
import pytest

from tests.test_metric_ruling_contract import (
    RULINGS,
    RulingCase,
    ruling_case,  # noqa: F401
)
from tests.test_system_contract import DEPARTMENTS, ROLES, USERS, assert_status


@pytest.mark.parametrize("disabled", ["user", "role", "department"])
def test_inactive_ruling_owner_excluded_from_options_and_creation(
    request: pytest.FixtureRequest, disabled: str,
) -> None:
    case: RulingCase = request.getfixturevalue("ruling_case")
    owner_id = case.card_input["owner_user_id"]
    department_id = case.card_input["positions"][1]["department_id"]

    def owners() -> set[int]:
        options = case.client.get(f"{RULINGS}/creation-options", headers=case.admin)
        assert_status(options, 200)
        return {record["user_id"] for record in options.json()["owners"]}

    assert owner_id in owners()
    target = {
        "user": f"{USERS}/{owner_id}",
        "role": f"{ROLES}/{case.role_id}",
        "department": f"{DEPARTMENTS}/{department_id}",
    }[disabled]
    assert_status(case.client.post(f"{target}/disable", headers=case.admin), 204)
    selectable = owner_id in owners()
    created = case.client.post(RULINGS, headers=case.admin, json=case.card_input)
    assert (selectable, created.status_code) == (False, 422)


def test_disabled_position_unavailable_for_new_rulings_but_history_survives(
    request: pytest.FixtureRequest,
) -> None:
    case: RulingCase = request.getfixturevalue("ruling_case")
    created = case.client.post(RULINGS, headers=case.admin, json=case.card_input)
    assert_status(created, 201)
    card = created.json()
    sales = case.card_input["positions"][0]["department_id"]
    endpoint = f"{DEPARTMENTS}/{sales}"
    assert_status(case.client.post(f"{endpoint}/disable", headers=case.admin), 204)
    previous = case.client.get(f"{RULINGS}/{card['id']}", headers=case.admin)
    assert_status(previous, 200)
    assert previous.json() == card
    options = case.client.get(f"{RULINGS}/creation-options", headers=case.admin)
    assert_status(options, 200)
    assert case.card_input["owner_user_id"] in {
        row["user_id"] for row in options.json()["owners"]
    }
    selectable = sales in {row["id"] for row in options.json()["departments"]}
    another = {**case.card_input, "name": "停用部门裁决新单"}
    attempted = case.client.post(RULINGS, headers=case.admin, json=another)
    assert (selectable, attempted.status_code) == (False, 422)
    assert_status(case.client.post(f"{endpoint}/enable", headers=case.admin), 204)
    assert_status(case.client.post(RULINGS, headers=case.admin, json=another), 201)
