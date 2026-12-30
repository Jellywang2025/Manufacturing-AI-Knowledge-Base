"""保存、重取、停用及授权证明都从真实 Web 入口校验。"""

from tests.test_spec07_exploration_protected import (
    ORDER,
    QUERY,
    RECEIVABLE_QUESTION,
    Site,
    business_writes,
)
from tests.test_spec07_exploration_protected import (
    site as protected_site,
)
from tests.test_system_contract import API, assert_status

ASSETS = f"{API}/exploration/assets"
site = protected_site


def test_draft_previews_both_actions_from_authorized_original(site: Site) -> None:
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    before = business_writes(site)
    for verb, action in (("暂停发货", "pause_shipment"), ("标记高危", "mark_high_risk")):
        form = site.question(f"请起草 {ORDER} {verb}提案")
        allowed = site.client.post(QUERY, headers=chair, json=form)
        assert_status(allowed, 200)
        result = allowed.json()
        assert result["draft"]["action"] == action
        assert result["draft"]["order_no"] == ORDER
        assert any(row.get("order_no") == ORDER for row in result["evidence"])
        denied = site.client.post(QUERY, headers=sales, json=form)
        assert_status(denied, 200)
        assert denied.json()["status"] == "restricted" and denied.json()["draft"] is None
    assert business_writes(site) == before


def test_verified_path_creates_reusable_guide_and_private_monitor(site: Site) -> None:
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    initial = business_writes(site)
    answer = site.client.post(QUERY, headers=chair, json=site.question(RECEIVABLE_QUESTION))
    assert_status(answer, 200)
    key = answer.json()["follow_up"]
    assert key

    form = {"kind": "monitor", "title": "回款周会", "follow_up": key}
    assert_status(site.client.post(ASSETS, headers=sales, json=form), 403)
    assert_status(site.client.post(ASSETS, headers=chair, json={**form, "follow_up": "unverified"}), 409)
    assert_status(site.client.post(ASSETS, headers=chair, json={**form, "query": "自定义脚本"}), 422)

    monitor = site.client.post(ASSETS, headers=chair, json=form)
    assert_status(monitor, 201)
    asset = f"{ASSETS}/{monitor.json()['id']}"
    again = site.client.post(f"{asset}/run", headers=chair)
    assert_status(again, 200)
    assert again.json()["metrics"] == answer.json()["metrics"]
    assert_status(site.client.get(asset, headers=sales), 404)
    hidden = site.client.get(f"{ASSETS}?kind=monitor", headers=sales)
    assert_status(hidden, 200)
    assert hidden.json()["total"] == 0

    update = {"title": "回款周会", "version": 1, "status": "disabled"}
    stopped = site.client.put(asset, headers=chair, json=update)
    assert_status(stopped, 200)
    assert stopped.json()["version"] == 2
    assert_status(site.client.put(asset, headers=chair, json=update), 409)
    assert_status(site.client.post(f"{asset}/run", headers=chair), 409)
    history = site.client.get(f"{asset}/history?status=disabled&limit=1", headers=chair)
    assert_status(history, 200)
    assert history.json()["total"] == 1
    [event] = history.json()["items"]
    detail = site.client.get(f"{asset}/history/{event['id']}", headers=chair)
    assert_status(detail, 200)
    assert detail.json()["before"]["status"] == "active"
    assert detail.json()["after"]["status"] == "disabled"

    guide = site.client.post(ASSETS, headers=chair, json={**form, "kind": "guide", "title": "回款查证指导书"})
    assert_status(guide, 201)
    assert guide.json()["status"] == "pending"
    source = site.client.get(f"{API}/knowledge/rule-assets/{guide.json()['guide_id']}", headers=chair)
    assert_status(source, 200)
    assert source.json()["title"] == "回款查证指导书"
    assert business_writes(site) == initial
