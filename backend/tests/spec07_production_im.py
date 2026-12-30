"""四服务中从 MCP 生成高危催收卡。独立 HTTPS 端点仅应答合成飞书协议。"""

import asyncio
import os
import ssl
from dataclasses import asdict
from pathlib import Path
from time import perf_counter, sleep
from urllib.parse import parse_qs, urlsplit

from httpx import Client
from sqlalchemy import select

from app.modules.harness.models import Outbox
from app.modules.im.models import ImCard, ImReceipt
from app.modules.system.models import AuditLog
from tests.im_security_06b.platforms import SentCard, Settings, click
from tests.spec07_production import Auth, Case
from tests.spec07_production_locks import Lab, lab, sample_orders  # noqa: F401
from tests.spec07_samples import Samples
from tests.test_06b_im_security_contract import HARNESS, IM, ME
from tests.test_mcp_enterprise_contract import PUBLICATION, READINESS, mcp_session, result_data
from tests.test_system_contract import MCP_TOKENS, assert_status, headers, mcp_token_payload

PLATFORM = f"{IM}/providers/feishu"
APPROVAL = (.6, .8, 1.)


def connect(site: Lab, wire: Client, auth: Auth, chair: Auth, settings: Settings) -> tuple[int, str]:
    wire.post("/fixture/setup", json=asdict(settings)).raise_for_status()
    created = site.client.put(PLATFORM, headers=auth, json=settings.payload())
    assert_status(created, 200, 201)
    sync = site.client.post(f"{PLATFORM}/sync", headers=auth)
    assert_status(sync, 200, 201, 202)
    assert sync.json()["sync_id"]
    members = site.get(f"{IM}/employees?provider=feishu", auth)["items"]
    employee, = (row for row in members if row["external_id"] == "ou_contract_member")
    user = site.get(ME, chair)
    activated = site.client.post(f"{IM}/employees/{employee['id']}/activate", headers=auth, json={
        key: user[key] for key in ("user_id", "role_ids", "data_scope")
    })
    assert_status(activated, 200, 201, 204)
    return created.json()["id"], employee["external_id"]


def await_card(site: Lab, workspace: int, proposal: int, actor: int, config: int) -> tuple[int, str]:
    deadline = perf_counter() + 60
    while perf_counter() < deadline:
        with site.db() as db:
            card = db.execute(select(ImCard.id, ImCard.remote_id).filter_by(
                workspace_id=workspace, proposal_id=proposal, config_id=config, user_id=actor,
            )).one_or_none()
            if card and card.remote_id:
                return card.id, card.remote_id
        sleep(.025)
    raise AssertionError(f"未收到提案 {proposal} 的平台卡片")


def approve(
    site: Lab, workspace: int, actor: int, config: int, member: str, settings: Settings, wire: Client,
    proposal: int, card: int, remote: str, sample: Case,
) -> None:
    message = wire.get(f"/fixture/card/{remote}").raise_for_status().json()
    sent = SentCard(message["message"], message["body"])
    assert sent.message == remote and sent.body["receive_id"] == member
    started = perf_counter()
    start = site.client.get(f"{IM}/oauth/feishu/start", params={"workspace_id": workspace})
    assert_status(start, 200)
    target = urlsplit(start.json()["authorization_url"])
    assert target.hostname == "accounts.feishu.cn"
    state, = parse_qs(target.query)["state"]
    code = wire.get("/fixture/oauth").raise_for_status().json()["code"]
    auth = site.client.post(f"{IM}/oauth/feishu/callback", json={"state": state, "code": code})
    assert_status(auth, 200)
    acting = headers(auth.json()["access_token"], workspace)
    assert site.get(ME, acting)["user_id"] == actor
    path = f"{HARNESS}/proposals/{proposal}"
    source = site.get(path, acting)
    assert source["status"] == "pending" and source["assignee_id"] == actor
    sample["oauth"] = perf_counter() - started
    request = click(settings, member, remote, "approve", value=sent.feishu_value("approve"))
    started = perf_counter()
    approved = site.client.post(f"{IM}/callbacks/feishu/{config}", content=request.body,
                                headers=request.headers, params=request.query)
    assert_status(approved, 200, 204)
    with site.db() as db:
        audit = db.scalars(select(AuditLog.id).filter_by(
            workspace_id=workspace, user_id=actor, resource_id=proposal, action="harness.decision.approve",
        )).one()
        event = db.scalars(select(Outbox.event_id).filter_by(
            workspace_id=workspace, proposal_id=proposal, event_type="proposal.approved",
        )).one()
        receipt = db.scalars(select(ImReceipt.status).filter_by(config_id=config, card_id=card)).one()
    sample.update(approve=perf_counter() - started, audit=audit, event=event, receipt=receipt)
    assert receipt == "refreshed"
    assert site.get(path, acting)["status"] == "approved"


def test_mcp_to_feishu(lab: Lab) -> None:  # noqa: F811
    edge = Path(os.environ["MAKB_07_EDGE"])
    wire_token = (edge / "wire.bearer").read_text(encoding="ascii").strip()
    tls = ssl.create_default_context(cafile=str(edge / "wire.pem"))
    seed = lab.seed()
    workspace = seed["workspace"]["id"]
    admin, actor = headers(lab.admin, workspace), lab.as_role(seed, "老板")
    user = lab.get(ME, actor)["user_id"]
    settings = Settings.example("feishu", str(workspace))
    group = Samples(lab.folder, "mcp-im", {
        "query": (2, 2.5, 3), "draft": APPROVAL, "send": (3, 5, 10), "approve": APPROVAL,
    }, smoke=lab.smoke)
    numbers = sample_orders(lab, seed, group.count, "COLLECT")
    gate = lab.get(READINESS, admin)
    assert gate["status"] in {"green", "yellow"}
    publishing: Case = {"published": True}
    if gate["status"] == "yellow":
        publishing.update(confirm_warnings=True, warning_revision=gate["warning_revision"])
    assert_status(lab.client.put(PUBLICATION, headers=admin, json=publishing), 204)

    async def trials(token: str, wire: Client, config: int, member: str) -> None:
        async with mcp_session("http-sse", os.environ["MAKB_07_URL"], token) as assistant:
            for index, number in enumerate(numbers):
                with group.trial(index) as sample:
                    sample.update(order=number, workspace=workspace)
                    started = perf_counter()
                    reply = await assistant.call_tool("explore_business", {
                        "question": f"请起草 {number} 标记高危催收的 STOP 提案并等待人工确认。",
                        "business_date": seed["business_date"],
                    })
                    draft = result_data(reply)["draft"]
                    sample["query"] = perf_counter() - started
                    assert draft["order_no"] == number and draft["action"] == "mark_high_risk"
                    started = perf_counter()
                    receipt = result_data(await assistant.call_tool("draft_stop", draft))
                    posted = perf_counter()
                    assert receipt["status"] == "pending"
                    proposal = receipt["proposal_id"]
                    sample["proposal"] = proposal
                    view = await asyncio.to_thread(lab.get, f"{HARNESS}/proposals/{proposal}", actor)
                    sample["draft"] = perf_counter() - started
                    assert view["status"] == "pending" and view["fact_version"] == draft["fact_version"]
                    card, remote = await asyncio.to_thread(await_card, lab, workspace, proposal, user, config)
                    sample.update(send=perf_counter() - posted, card=card)
                    await asyncio.to_thread(approve, lab, workspace, user, config, member,
                                            settings, wire, proposal, card, remote, sample)

    try:
        with Client(base_url="https://127.0.0.1:17407", verify=tls, trust_env=False,
                    headers={"Authorization": f"Bearer {wire_token}"}) as wire:
            config, member = connect(lab, wire, admin, actor, settings)
            issued = lab.client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(user))
            assert_status(issued, 201)
            token = issued.json()
            try:
                asyncio.run(trials(token["plain_token"], wire, config, member))
            finally:
                assert_status(lab.client.post(f"{MCP_TOKENS}/{token['id']}/revoke", headers=admin), 200, 204)
    finally:
        assert_status(lab.client.put(PUBLICATION, headers=admin, json={"published": False}), 204)
    group.check()
