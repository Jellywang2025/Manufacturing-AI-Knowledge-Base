"""验证同一拒绝在 Web 与企业工具间的归属、回滚及故障边界。"""

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.modules.exploration.models import ExplorationAsset
from app.modules.system.models import AuditLog
from tests import test_spec07_exploration_protected as web
from tests.test_mcp_enterprise_contract import assert_tool_denied, mcp_session, serve_http
from tests.test_spec07_exploration_assets import ASSETS
from tests.test_spec07_mcp_protected import DRAFT, issue, publish

site = web.site


def records(site: web.Site) -> dict[int, AuditLog]:
    with site.app.state.session_factory() as db:
        return {entry.id: entry for entry in db.scalars(select(AuditLog))}


def test_enterprise_draft_has_one_channel_outcome(site: web.Site) -> None:
    publish(site)
    chair = site.sign_in("老板")
    restricted = issue(site, "销售专员")
    draft = web.draft_intent(site, chair)
    initial = web.business_writes(site)
    before = records(site)

    async def request(origin: str) -> None:
        async with mcp_session("http-sse", origin, restricted) as session:
            await assert_tool_denied(session, DRAFT, draft)

    with serve_http(sqlite_inline_worker=False) as origin:
        asyncio.run(request(origin))
    assert web.business_writes(site) == initial
    outcomes = [
        log for key, log in records(site).items()
        if key not in before and (
            log.action.startswith("mcp.call.") or log.action.startswith("exploration.")
        )
    ]
    assert len(outcomes) == 1
    entry = outcomes[0]
    assert entry.action == "mcp.call.draft_stop.denied"
    assert entry.user_id == site.account("销售专员")["user_id"] and entry.workspace_id == site.id
    assert entry.mcp_token_id is not None and not entry.diff
    print("MCP 单独拒绝记录，空间、主体及零业务写入已核对")


@pytest.mark.parametrize("status", [409, 503, 500])
def test_rolled_back_monitor_after_flush(site: web.Site, status: int) -> None:
    # 在独占数据库第一次业务 flush 后注入失败。已落 SQL 必须回滚，不能提交成功审计。
    auth = site.sign_in("财务总监")
    result = site.client.post(web.QUERY, headers=auth, json=site.question(web.RECEIVABLE_QUESTION))
    assert result.status_code == 200
    created = site.client.post(ASSETS, headers=auth, json={
        "title": "每月回款核查", "kind": "monitor", "follow_up": result.json()["follow_up"],
    })
    assert created.status_code == 201
    url = f"{ASSETS}/{created.json()['id']}"
    original = web.get(site, auth, url)
    history = web.get(site, auth, f"{url}/history")
    before = records(site)
    marker = "核对材料仅本人可见"
    flushed: list[bool] = []

    def abort(db: Session, _context: object) -> None:
        if any(isinstance(item, ExplorationAsset) and item.title == marker for item in db.dirty):
            flushed.append(True)
            if status == 503:
                raise TimeoutError()
            raise HTTPException(status, "合成处置结果")

    event.listen(Session, "after_flush", abort)
    try:
        reply = site.client.put(url, headers=auth, json={
            "version": original["version"], "title": marker, "status": "disabled",
        })
    finally:
        event.remove(Session, "after_flush", abort)
    assert flushed == [True] and reply.status_code == status
    assert web.get(site, auth, url) == original and web.get(site, auth, f"{url}/history") == history
    after = [entry for key, entry in records(site).items() if key not in before]
    print("回滚后状态与历史未变", reply.status_code, [r.action for r in after])
    if status == 409:
        assert len(after) == 1 and after[0].action == "exploration.write.denied"
        assert not after[0].diff and after[0].resource_id is None
    else:
        assert after == []
