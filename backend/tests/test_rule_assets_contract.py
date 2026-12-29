from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session

from app.core.policy import background_web_context
from app.decision_ports import RiskFacts, RuleResult
from app.infra.db import Base
from app.main import create_app
from app.modules.system.models import (
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
    Workspace,
    utc_now,
)
from tests.test_system_contract import (
    API,
    MCP_TOKENS,
    JsonObject,
    assert_status,
    create_role,
    headers,
    role_payload,
)

ROOT = f"{API}/knowledge/rule-assets"


@dataclass
class Case:
    client: TestClient
    workspace: int
    fde: dict[str, str] = field(repr=False)
    chair: dict[str, str] = field(repr=False)
    chair_id: int
    reader: dict[str, str] = field(repr=False)
    reader_id: int
    reader_role_id: int
    other_workspace: int


@pytest.fixture
def case(isolated_env: dict[str, str]) -> Iterator[Case]:
    from app.modules.rule_assets.assembly import PERMISSIONS, ROUTERS, install

    app = create_app(
        module_routers=ROUTERS, module_permissions={**PERMISSIONS, "harness:decide": "企业业务决策"},
    )
    install(app)
    with TestClient(app) as client, app.state.session_factory() as db:
        workspace = Workspace(code="rule-test", name="规则案例")
        other = Workspace(code="rule-other", name="其他企业")
        db.add_all([workspace, other])
        db.flush()
        chair = User(workspace_id=workspace.id, username="rule-chair", password_hash="")
        reader = User(workspace_id=workspace.id, username="rule-reader", password_hash="")
        fde = User(username="rule-fde", is_fde_admin=True, password_hash="")
        db.add_all([chair, reader, fde])
        db.flush()
        for user, codes in (
            (chair, {"rules:read", "rules:activate", "harness:decide", "analytics:metric:receivables",
                     "otc:commitment:read"}),
            (reader, {"rules:read"}),
        ):
            role = Role(workspace_id=workspace.id, code=user.username, name=user.username, data_scope="ALL")
            db.add(role)
            db.flush()
            db.add(UserRole(role_id=role.id, user_id=user.id))
            for code in codes:
                assert db.get(Permission, code) is not None
                db.add(RolePermission(role_id=role.id, permission_code=code))
        db.commit()

        def auth(user: User) -> dict[str, str]:
            return headers(app.state.session_tokens.issue(user.id, user.auth_version), workspace.id)

        yield Case(client, workspace.id, auth(fde), auth(chair), chair.id, auth(reader), reader.id, role.id, other.id)


def receivable_rule(title: str = "月底回款跟进") -> JsonObject:
    return {
        "kind": "rule", "object_type": "receivable", "title": title, "summary": "复核后跟进大额回款",
        "content": {"groups": [[{"metric": "amount_due", "operator": "gte", "threshold": "150000"}]],
                    "action": "observe", "level": "normal"},
    }


def commitment_guide() -> JsonObject:
    return {
        "kind": "guide", "object_type": "commitment", "title": "订单协商", "summary": "问数到问策",
        "content": {"steps": [
            {"phase": phase, "title": title, "instruction": title, "skill_template": f"列出{title}证据"}
            for phase, title in (("query", "核对原单"), ("diagnose", "检查原因"), ("advise", "列举选项"))
        ]},
    }


def test_industry_rules_distinguish_unknown_facts_and_match_two_risks():
    from app.modules.rule_assets.service import RuleAssets

    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    service = RuleAssets()
    now = datetime(2026, 12, 29, tzinfo=UTC)

    with Session(engine) as db:
        def evaluate(facts: RiskFacts) -> RuleResult:
            return service.evaluate(db, facts, now=now)

        receivable = RiskFacts(1, "receivable", "HX-HT002", "r1", {
            "amount_due": Decimal("180000.01"), "days_overdue": Decimal(-3),
        })
        commitment = RiskFacts(1, "commitment", "123", "c1", {"priority": True, "promise_invalid": True})
        assert evaluate(receivable) == RuleResult("industry", True, "high")
        assert evaluate(commitment) == RuleResult("industry", True, "high")
        assert evaluate(RiskFacts(1, "receivable", "HX-HT003", "r1", {
            "amount_due": Decimal("180000.01"),
        })) == RuleResult("none", False, "normal")
        assert evaluate(RiskFacts(1, "commitment", "124", "c1", {
            "priority": False, "days_late": Decimal(8), "promise_invalid": True,
        })) == RuleResult("none", False, "normal")
    engine.dispose()


def test_fde_edits_and_submits_only_current_rule_chair_activates_and_versions_diff(case: Case):
    client = case.client
    assert_status(client.get(ROOT), 401)
    assert_status(client.post(ROOT, headers=case.chair, json=receivable_rule()), 403)
    injected = receivable_rule()
    injected["content"]["groups"][0][0]["script"] = "untrusted()"
    response = client.post(ROOT, headers=case.fde, json=injected)
    assert_status(response, 422)
    assert "untrusted" not in response.text
    created = client.post(ROOT, headers=case.fde, json=receivable_rule())
    assert_status(created, 201)
    target = f"{ROOT}/{created.json()['asset_id']}"
    assert_status(client.get(target, headers=case.reader), 404)
    assert_status(client.post(f"{target}/submit", headers=case.fde, json={"version": 1}), 200)
    assert client.get(f"{ROOT}/pending", headers=case.chair).json()["total"] == 1
    decide = f"{target}/decisions"
    assert_status(client.post(decide, headers=case.fde, json={"version": 1, "action": "activate"}), 403)
    assert_status(client.post(decide, headers=case.chair, json={"version": 1, "action": "return",
                                                               "reason": "补交口径"}), 200)
    assert_status(client.post(f"{target}/submit", headers=case.fde, json={"version": 1}), 409)
    updated = receivable_rule("修订后回款跟进")
    del updated["kind"], updated["object_type"]
    assert_status(client.patch(target, headers=case.fde, json={**updated, "version": 1}), 200)
    assert_status(client.post(f"{target}/submit", headers=case.fde, json={"version": 2}), 200)
    assert_status(client.post(decide, headers=case.chair, json={"version": 1, "action": "activate"}), 409)
    assert_status(client.post(decide, headers=case.chair, json={"version": 2, "action": "activate"}), 200)
    assert_status(client.post(decide, headers=case.chair, json={"version": 2, "action": "activate"}), 409)
    assert client.get(target, headers=case.reader).json()["title"] == "修订后回款跟进"
    diff = client.get(f"{target}/diff", headers=case.chair, params={"before": 1, "after": 2}).json()
    assert (diff["before"]["title"], diff["after"]["title"]) == ("月底回款跟进", "修订后回款跟进")
    events = client.get(f"{target}/events", headers=case.chair, params={
        "status": "returned", "actor_id": case.chair_id,
    })
    assert_status(events, 200)
    (returned,) = events.json()["items"]
    detail = client.get(f"{target}/events/{returned['id']}", headers=case.chair)
    assert_status(detail, 200)
    assert detail.json()["reason"] == "补交口径"
    assert detail.json()["snapshot"]["title"] == "月底回款跟进"
    other_actor = client.get(f"{target}/events", headers=case.chair, params={
        "status": "returned", "actor_id": case.reader_id,
    })
    assert_status(other_actor, 200)
    assert other_actor.json()["total"] == 0
    assert_status(client.get(f"{target}/versions/1", headers=case.reader), 404)
    assert_status(client.post(f"{target}/disable", headers=case.fde, json={"version": 2}), 403)
    assert_status(client.post(
        f"{target}/disable", headers=case.chair, json={"version": 2, "expected_status": "pending"},
    ), 409)
    assert client.get(target, headers=case.chair).json()["status"] == "active"
    assert_status(client.post(f"{target}/disable", headers=case.chair, json={"version": 2}), 200)
    assert_status(client.get(target, headers=case.reader), 404)
    assert_status(client.get(f"{target}/versions/2", headers=case.reader), 200)


def test_guide_steps_are_reusable_only_after_activation(case: Case):
    client = case.client
    guide = commitment_guide()
    response = client.post(ROOT, headers=case.fde, json=guide)
    assert_status(response, 201)
    asset = response.json()["asset_id"]
    resource = f"{ROOT}/{asset}"
    reuse = f"{ROOT}/guides?object_type=commitment"
    assert_status(client.post(f"{resource}/submit", headers=case.fde, json={"version": 1}), 200)
    assert client.get(reuse, headers=case.reader).json() == []
    assert_status(client.post(f"{resource}/decisions", headers=case.chair,
                              json={"version": 1, "action": "activate"}), 200)
    assert client.get(reuse, headers=case.reader).json() == [{
        "asset_id": asset, "version": 1, "object_type": "commitment", "title": "订单协商",
        "steps": guide["content"]["steps"],
    }]


@pytest.mark.parametrize("binding", ["role", "user"])
def test_mcp_binding_reuses_only_authorized_published_guides(case: Case, binding: str):
    client = case.client
    expires = (utc_now() + timedelta(hours=1)).isoformat()
    source = case.reader_role_id if binding == "role" else case.reader_id
    issued = client.post(MCP_TOKENS, headers=case.fde, json={
        "name": "生效指导书读取", "expires_at": expires, f"bound_{binding}_id": source,
    })
    assert_status(issued, 201)
    credential = issued.json()
    auth = headers(credential["plain_token"])
    denied_role = create_role(client, case.fde, role_payload("SELF_ONLY"))["id"]
    denied = client.post(MCP_TOKENS, headers=case.fde, json={
        "name": "无规则读权", "expires_at": expires, "bound_role_id": denied_role,
    })
    assert_status(denied, 201)
    guide = commitment_guide()
    created = client.post(ROOT, headers=case.fde, json=guide)
    assert_status(created, 201)
    asset = created.json()["asset_id"]
    resource = f"{ROOT}/{asset}"
    reuse = f"{ROOT}/guides?object_type=commitment"
    assert client.get(reuse, headers=auth).json() == []
    assert_status(client.get(reuse, headers=headers(credential["plain_token"], case.other_workspace)), 403)
    assert_status(client.get(reuse, headers=headers(denied.json()["plain_token"])), 403)
    assert_status(client.get(ROOT, headers=auth), 403)
    assert_status(client.post(f"{resource}/submit", headers=case.fde, json={"version": 1}), 200)
    assert_status(client.post(f"{resource}/decisions", headers=auth,
                              json={"version": 1, "action": "activate"}), 403)
    assert_status(client.post(f"{resource}/decisions", headers=case.chair,
                              json={"version": 1, "action": "activate"}), 200)
    edit = {**guide, "title": "未发布调整", "version": 1}
    del edit["kind"], edit["object_type"]
    assert_status(client.patch(resource, headers=case.fde, json=edit), 200)
    response = client.get(reuse, headers=auth)
    assert_status(response, 200)
    assert response.json() == [{
        "asset_id": asset, "version": 1, "object_type": "commitment", "title": "订单协商",
        "steps": guide["content"]["steps"],
    }]
    assert_status(client.post(f"{resource}/disable", headers=case.chair, json={"version": 2}), 200)
    assert client.get(reuse, headers=auth).json() == []
    assert_status(client.post(f"{MCP_TOKENS}/{credential['id']}/revoke", headers=case.fde), 204)
    assert_status(client.get(reuse, headers=auth), 401)


def test_each_ledger_rejects_invalid_status_before_query(case: Case):
    created = case.client.post(ROOT, headers=case.fde, json=receivable_rule())
    assert_status(created, 201)
    asset = created.json()["asset_id"]
    for path, allowed in (
        (ROOT, "draft"), (f"{ROOT}/pending", "pending"), (f"{ROOT}/exceptions", "revoked"),
        (f"{ROOT}/{asset}/events", "draft"), (f"{ROOT}/{asset}/versions", "recorded"),
    ):
        ok = case.client.get(path, headers=case.chair, params={"status": allowed})
        assert_status(ok, 200)
        for invalid in ("bad\x00status", "invalid_state"):
            response = case.client.get(path, headers=case.chair, params={"status": invalid})
            assert_status(response, 422)
            assert set(response.json()) == {"detail"}
        invalid_q = case.client.get(path, headers=case.chair, params={"q": "bad\x00query"})
        assert_status(invalid_q, 422)


def test_special_approval_is_once_per_proposal_and_expires_at_business_midnight(case: Case):
    from app.modules.rule_assets.exceptions import business_day
    from app.modules.rule_assets.service import RuleAssets

    before_activation = utc_now()
    rule = receivable_rule()
    rule["content"].update(action="trigger", level="normal")
    response = case.client.post(ROOT, headers=case.fde, json=rule)
    assert_status(response, 201)
    rule_id = response.json()["asset_id"]
    path = f"{ROOT}/{rule_id}"
    assert_status(case.client.post(f"{path}/submit", headers=case.fde, json={"version": 1}), 200)
    assert_status(case.client.post(f"{path}/decisions", headers=case.chair, json={"version": 1, "action": "activate"}), 200)
    now = utc_now()
    expires = business_day(now) + timedelta(days=1)
    facts = RiskFacts(case.workspace, "receivable", "HX-HT002", "r9", {
        "amount_due": Decimal("180000.01"), "days_overdue": Decimal(5),
    })
    service = RuleAssets()
    app = cast(FastAPI, case.client.app)
    with app.state.session_factory() as db:
        context = background_web_context(db, case.workspace, case.chair_id)
        assert service.evaluate(db, facts, now=before_activation).source == "industry"
        assert service.evaluate(db, facts, now=now) == RuleResult("factory", True, "normal", rule_id, 1)
        current = service.grant_exception(db, context, facts, proposal_id=1, expires_on=expires,
                                          reason="来款凭证待登记", propose_rule=True)
        db.commit()
        assert service.grant_exception(db, context, facts, proposal_id=1, expires_on=expires,
                                       reason="来款凭证待登记", propose_rule=True) == current
        assert service.evaluate(db, facts, now=now + timedelta(days=1)).source == "exception"
        assert service.evaluate(db, facts, now=now + timedelta(days=2)).source == "factory"
    assert case.client.get(f"{ROOT}/pending", headers=case.chair).json()["total"] == 1
    ledger = case.client.get(f"{ROOT}/exceptions", headers=case.chair).json()
    assert ledger["total"] == 1
    assert ledger["items"][0]["expires_on"] == expires.isoformat()
    assert ledger["items"][0]["reason"] == "来款凭证待登记"
    assert case.client.get(f"{ROOT}/exceptions", headers=case.reader).json()["total"] == 0
    assert_status(case.client.get(f"{ROOT}/exceptions/{current}", headers=case.reader), 404)
    assert_status(case.client.post(f"{ROOT}/exceptions/{current}/revoke", headers=case.chair, json={}), 200)
    with app.state.session_factory() as db:
        assert service.evaluate(db, facts, now=utc_now()).source == "factory"


@pytest.mark.slow
def test_rule_and_guide_lists_and_exception_ledger_page_100000_per_entry(case: Case):
    from app.modules.rule_assets.models import Asset, AssetVersion, OrderException
    from app.modules.rule_assets.rules import DEFAULTS

    app = cast(FastAPI, case.client.app)
    now = utc_now()
    count = 100_000
    payloads = (DEFAULTS["commitment"].content().model_dump(mode="json"), commitment_guide()["content"])
    # 等时戳数据专门验证第二排序键，分批写入避免在数据构造侧保留十万对象。
    with app.state.session_factory() as db:
        for start in range(0, count, 1000):
            batch = range(start + 1, start + 1001)
            for (kind, offset), content in zip((("rule", 0), ("guide", count)), payloads, strict=True):
                cards = [{
                    "id": i + offset, "workspace_id": case.workspace, "kind": kind, "object_type": "commitment",
                    "source": "factory", "title": f"账台-{i:06d}", "summary": "合成分页证据", "version": 1,
                    "status": "draft", "created_at": now, "updated_at": now,
                } for i in batch]
                db.execute(insert(Asset), cards)
                db.execute(insert(AssetVersion), [{
                    "asset_id": card["id"], "workspace_id": case.workspace, "kind": kind, "version": 1,
                    "title": card["title"], "summary": card["summary"], "content": content,
                    "actor_id": case.chair_id, "created_at": now,
                } for card in cards])
            db.execute(insert(OrderException), [{
                "workspace_id": case.workspace, "proposal_id": i, "risk": "commitment", "object_id": str(i),
                "fact_version": "page-fixture", "actor_id": case.chair_id,
                "expires_on": now.date() + timedelta(days=3), "created_at": now,
            } for i in batch])
        db.commit()
    for kind, offset in (("rule", 0), ("guide", count)):
        result = case.client.get(ROOT, headers=case.fde, params={
            "kind": kind, "limit": 2, "offset": 99998, "status": "draft", "q": "账台-",
        })
        assert_status(result, 200)
        page = result.json()
        assert (page["total"], page["offset"], page["limit"]) == (count, 99998, 2)
        assert [row["id"] for row in page["items"]] == [offset + 2, offset + 1]
    ledger = case.client.get(f"{ROOT}/exceptions", headers=case.chair, params={"limit": 2, "offset": 99998}).json()
    assert ledger["total"] == count
    assert [row["object_id"] for row in ledger["items"]] == ["2", "1"]
    empty = case.client.get(f"{ROOT}/exceptions", headers=case.chair, params={"limit": 2, "offset": count}).json()
    assert empty == {"items": [], "total": count, "limit": 2, "offset": count}
