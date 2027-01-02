"""同一华兴空间从待激活到业务入箱、原单特批和全局追溯。"""

from datetime import date, timedelta
from decimal import Decimal
from time import perf_counter
from typing import Any

import pytest
from sqlalchemy import delete, event, select

from app.modules.harness.models import Followup, Outbox
from app.modules.system.models import Role, RolePermission
from tests import test_06b_im_security_contract as platform
from tests.test_system_contract import API, assert_status, headers, login

app = platform.app
ASSETS = f"{API}/knowledge/rule-assets"
DESK = f"{API}/harness"


@pytest.mark.slow
@pytest.mark.system_postgres
def test_repeated_handovers_do_not_repeat_source_checks(app: platform.App) -> None:
    """同一订单反复拍板，审批人收件箱不应逐条重读相同原单和接收岗位。"""
    client = app.client
    created = client.post(
        f"{API}/workspaces/sandbox/otc", headers=headers(app.token), json={"code": "hx-06b-repeat"},
    )
    assert_status(created, 201)
    sample = created.json()
    workspace = sample["workspace"]["id"]
    accounts = {row["role"]: row for row in sample["accounts"]}

    def actor(role: str) -> dict[str, str]:
        account = accounts[role]
        session = login(client, account["username"], account["initial_password"])
        return headers(session["access_token"], workspace)

    chair, sales = actor("老板"), actor("销售专员")
    platform.drain(app)
    inbox = f"{DESK}/inbox"
    proposals = client.get(inbox, headers=chair, params={"kind": "proposal"})
    assert_status(proposals, 200)
    (card,) = (item for item in proposals.json()["items"] if item["risk"] == "commitment")
    approved = client.post(
        f"{DESK}/proposals/{card['proposal_id']}/decisions",
        headers=chair,
        json={"version": card["version"], "fact_version": card["fact_version"], "action": "approve"},
    )
    assert_status(approved, 200)
    platform.drain(app)
    with app.sessions() as db:
        engine = db.get_bind()
        original = db.scalars(select(Followup).where(Followup.workspace_id == workspace)).one()
        assert original.recipient_id is not None

    def measure(count: int) -> int:
        queries = 0

        def observe(*_args: Any) -> None:
            nonlocal queries
            queries += 1

        event.listen(engine, "before_cursor_execute", observe)
        try:
            start = perf_counter()
            response = client.get(inbox, headers=chair, params={"limit": 20, "offset": 0})
            elapsed = perf_counter() - start
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert_status(response, 200)
        assert all(item["kind"] != "followup" for item in response.json()["items"])
        print(f"handovers={count} queries={queries} elapsed_ms={elapsed * 1000:.3f}", flush=True)
        return queries

    baseline = measure(1)
    previous = 1
    for count in (25, 54):
        with app.sessions.begin() as db:
            db.add_all(
                Followup(
                    workspace_id=workspace, proposal_id=original.proposal_id,
                    recipient_id=original.recipient_id, event_id=f"handover-{index}",
                    created_at=original.created_at,
                )
                for index in range(previous, count)
            )
        previous = count
        expanded = measure(count)
    assert expanded <= baseline
    own = client.get(inbox, headers=sales, params={"kind": "followup", "limit": 20, "offset": 40})
    assert_status(own, 200)
    assert own.json()["total"] == 54 and len(own.json()["items"]) == 14
    done = client.post(f"{DESK}/followups/{original.id}/complete", headers=sales)
    assert_status(done, 204)

    # 同一原单下混有已完成、仍可办理和暂未分配的事项，不能按原单合并权限。
    with app.sessions.begin() as db:
        vacant = Followup(
            workspace_id=workspace, proposal_id=original.proposal_id, recipient_id=None,
            event_id="handover-vacant", created_at=original.created_at,
        )
        db.add(vacant)
        db.flush()
        vacant_id = vacant.id
    reassignment = {"kind": "followup", "status": "unassigned"}
    pending = client.get(inbox, headers=chair, params=reassignment)
    assert_status(pending, 200)
    assert [item["id"] for item in pending.json()["items"]] == [vacant_id]

    with app.sessions.begin() as db:
        sales_role = select(Role.id).where(Role.workspace_id == workspace, Role.code == "sales-clerk")
        db.execute(delete(RolePermission).where(
            RolePermission.role_id.in_(sales_role),
            RolePermission.permission_code == "otc:commitment:read",
        ))
    lost = client.get(inbox, headers=chair, params=reassignment)
    assert_status(lost, 200)
    assert lost.json()["total"] == 54
    hidden = client.get(inbox, headers=sales, params={"kind": "followup"})
    assert_status(hidden, 200)
    assert hidden.json()["total"] == 0


@pytest.mark.slow
@pytest.mark.system_postgres
def test_huaxing_story_six_runs_on_live_rules_and_real_consumers(app: platform.App) -> None:
    client = app.client
    created = client.post(
        f"{API}/workspaces/sandbox/otc", headers=headers(app.token), json={"code": "hx-06b-story"},
    )
    assert_status(created, 201)
    sample = created.json()
    workspace = sample["workspace"]["id"]
    today = date.fromisoformat(sample["business_date"])
    accounts = {row["role"]: row for row in sample["accounts"]}

    def actor(role: str) -> dict[str, str]:
        account = accounts[role]
        session = login(client, account["username"], account["initial_password"])
        return headers(session["access_token"], workspace)

    chair, director, finance = actor("老板"), actor("财务总监"), actor("财务专员")

    def inbox(auth: dict[str, str], kind: str) -> list[dict[str, Any]]:
        result = client.get(f"{DESK}/inbox", headers=auth, params={"kind": kind, "limit": 20})
        assert_status(result, 200)
        return result.json()["items"]

    def history(auth: dict[str, str], kind: str) -> list[dict[str, Any]]:
        result = client.get(f"{API}/workspaces/{workspace}/history", headers=auth,
                            params={"category": "business", "kind": kind})
        assert_status(result, 200)
        rows = result.json()["items"]
        assert rows
        detail = client.get(rows[0]["detail_url"], headers=auth)
        assert_status(detail, 200)
        assert str(detail.json()["id"]) == str(rows[0]["id"])
        return rows

    assets = inbox(chair, "asset")
    assert {row["asset_kind"] for row in assets} == {"rule", "guide"}
    for row in assets:
        target = f"{DESK}/assets/{row['asset_id']}/decisions"
        body = {"version": row["version"], "action": "activate"}
        assert_status(client.post(target, headers=director, json=body), 403)
        assert_status(client.post(target, headers=chair, json=body), 200)
    assert not inbox(chair, "asset")
    guide = client.get(f"{ASSETS}/guides", params={"object_type": "commitment"}, headers=director)
    assert_status(guide, 200)
    assert [step["phase"] for step in guide.json()[0]["steps"]] == ["query", "diagnose", "advise"]
    history(chair, "rule_rule_event")
    history(director, "rule_guide_version")
    history(app.auth(workspace), "im_sandbox")

    platform.drain(app)
    deliveries = [item for item in inbox(chair, "proposal") if item["risk"] == "commitment"]
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert_status(client.get(f"{DESK}/proposals/{delivery['proposal_id']}", headers=director), 404)
    prior = inbox(director, "proposal")
    assert any(row["facts"].get("合同号") == "HX-HT002" for row in prior)
    assert all(row["facts"].get("合同号") != "HX-HT001" for row in prior)

    overview = f"{API}/analysis/overview"
    original = next(row for row in client.get(overview, headers=chair).json()["receivables"]
                    if row["contract_no"] == "HX-HT001")
    supplement = f"{overview}/receivables/{original['id']}/supplement"

    def due(days: int) -> None:
        def latest_event():
            with app.sessions() as db:
                return db.scalar(select(Outbox).where(
                    Outbox.workspace_id == workspace, Outbox.event_type == "source.changed",
                ).order_by(Outbox.id.desc()).limit(1))

        before = latest_event()
        assert_status(client.put(supplement, headers=finance, json={
            "due_date": (today + timedelta(days=days)).isoformat(),
            "explanation": "核对验收回执确认账期", "payment_node": "验收后30天",
        }), 204)
        latest = latest_event()
        assert latest is not None and (before is None or latest.id > before.id)
        assert latest.payload == {"risk": "receivable", "keys": [original["id"]]}

    due(-15)
    platform.drain(app)
    (payment,) = (row for row in inbox(director, "proposal") if row["facts"].get("合同号") == "HX-HT001")
    assert Decimal(payment["facts"]["未收金额（元）"]) == Decimal(1_200_000)
    due(15)
    stale = client.post(f"{DESK}/proposals/{payment['proposal_id']}/decisions", headers=director, json={
        "version": payment["version"], "fact_version": payment["fact_version"], "action": "approve",
    })
    assert_status(stale, 409)
    platform.drain(app)
    assert all(item["proposal_id"] != payment["proposal_id"] for item in inbox(director, "proposal"))

    def grant(card: dict[str, Any], *, propose_rule: bool) -> None:
        result = client.post(f"{DESK}/assistant/proposals/{card['proposal_id']}/decisions", headers=chair, json={
            "version": card["version"], "fact_version": card["fact_version"], "action": "exception",
            "reason": "客户书面同意保留原计划", "expires_on": (today + timedelta(days=7)).isoformat(),
            "propose_rule": propose_rule,
        })
        assert_status(result, 200)
        platform.drain(app)
        assert all(item["risk"] != "commitment" for item in inbox(chair, "proposal"))

    grant(delivery, propose_rule=True)
    assert any(row["asset_kind"] == "rule" for row in inbox(chair, "asset"))
    (first,) = history(chair, "rule_exception")
    assert_status(client.post(f"{ASSETS}/exceptions/{first['id']}/revoke", headers=chair, json={}), 200)
    platform.drain(app)
    (reopened,) = (item for item in inbox(chair, "proposal") if item["risk"] == "commitment")
    assert reopened["proposal_id"] != delivery["proposal_id"]
    grant(reopened, propose_rule=False)
    assert {row["status"] for row in history(chair, "rule_exception")} == {"active", "revoked"}
    history(chair, "rule_exception_revoked")
    history(chair, "harness_proposal")
