"""公开写入口同时验证用户确认过的复核单与目标。"""

from app.modules.fde_checklist.models import ChecklistItem
from tests.test_spec07_transfer_protected import (  # noqa: F401
    TransferCase,
    apply,
    exported,
    huaxing_fixture,
    preview,
    transfer,
)
from tests.test_system_contract import assert_status


def test_local_binding_checks_both_previews_and_preserves_the_winning_edit(transfer: TransferCase) -> None:  # noqa: F811
    client, headers = transfer.client, transfer.target
    target = int(headers["X-Workspace-Id"])
    with transfer.source.sessions.begin() as db:
        db.add(ChecklistItem(workspace_id=transfer.source.workspace, title="ROUND4 专用巡检事项",
                             guide="源厂业务说明", stage_code="quality", sort_order=935))
        first = ChecklistItem(workspace_id=target, title="目标厂首检", guide="首轮巡检", stage_code="quality", sort_order=935)
        second = ChecklistItem(workspace_id=target, title="目标厂复检", guide="次轮巡检", stage_code="quality", sort_order=936)
        db.add_all([first, second])
        db.flush()
        first_id, second_id = first.id, second.id
    package, download = exported(client, transfer.source.admin, ["milestones"])
    [entry] = [row for row in package["sections"]["milestones"] if row["sort_order"] == 935]
    assert_status(apply(client, headers, preview(client, headers, download.content)), 200)
    path = "/api/v1/transfer-pack/local-review/milestones/" + entry["code"]
    initial = client.get(path, headers=headers)
    assert_status(initial, 200)
    detail = initial.json()
    versions = {row["id"]: row["revision"] for row in detail["candidates"]}
    first_form = {"target_id": first_id, "revision": versions[first_id], "review_version": detail["version"]}
    second_form = {"target_id": second_id, "revision": versions[second_id], "review_version": detail["version"]}
    for omitted in ("revision", "review_version"):
        assert_status(client.put(path + "/binding", headers=headers, json={
            key: value for key, value in first_form.items() if key != omitted
        }), 422)
    with transfer.source.sessions.begin() as db:
        db.get_one(ChecklistItem, first_id).guide = "首轮巡检，已修订抽样计划"
    assert_status(client.put(path + "/binding", headers=headers, json=first_form), 409)
    winner = client.put(path + "/binding", headers=headers, json=second_form)
    assert_status(winner, 200)
    fresh = client.get(path, headers=headers).json()
    new_target_revision = next(row["revision"] for row in fresh["candidates"] if row["id"] == first_id)
    assert_status(client.put(path + "/binding", headers=headers, json={
        **first_form, "revision": new_target_revision,
    }), 409)
    assert client.get(path, headers=headers).json()["bound_id"] == second_id
    confirmed = client.put(path + "/binding", headers=headers, json={
        **first_form, "revision": new_target_revision, "review_version": fresh["version"],
    })
    assert_status(confirmed, 200)
    assert confirmed.json()["bound_id"] == first_id
