"""AC-05：源厂先提交用途改记时，同部署旧预览整包不得落地。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Connection, make_url

from app.modules.rule_assets.models import Asset
from app.modules.transfer_pack.models import LocalReview, PortableKey
from tests.spec07_samples import WAITERS
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_deferred import DELIVERY_QUESTION, activate, lookup, save
from tests.test_spec07_document_purpose import (
    SOP,
    SOP_KEYWORD,
    SOP_LINE,
    SOP_NAME,
    Scenario,
    upload,
)
from tests.test_spec07_exploration_protected import sandbox
from tests.test_spec07_legacy_download import export, planned_codes
from tests.test_spec07_transfer_protected import HISTORY, apply, preview
from tests.test_system_contract import (
    AUDIT_LOGS,
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_source_contract_change_commits_before_apply_of_mixed_guide_package(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("同部署迁厂交错使用 PostgreSQL 专用插件")
    with open_client() as client:
        client.base_url = "https://testserver"
        site = sandbox(client, admin_token(client, isolated_env), "hx-transfer-source-revocation")
        owner, manager = site.sign_in("老板"), site.sign_in("商务专员")
        probe = Scenario(site, owner)
        original = upload(probe, manager, SOP_NAME, SOP, SOP_KEYWORD, SOP_LINE)
        wait_for_template_indexes(client, {original.id})
        assert probe.purpose("source.general", original, manager, "general", (204,))
        document = probe.save("source.document", probe.query("source.query", original, read_only=False),
                              "guide", "泵站规程核验", allowed=True)
        assert not probe.failures, probe.failures
        assert_status(activate(site, owner, document["guide_id"], document["version"]), 200)
        ordinary = save(site, owner, lookup(site, owner, DELIVERY_QUESTION), "交付承诺核验")
        assert_status(ordinary, 201)
        assert_status(activate(site, owner, ordinary.json()["guide_id"], ordinary.json()["version"]), 200)
        _, downloaded = export(site, site.admin)

        workspace = create_workspace(client, site.root_token, "hx-transfer-target", "迁厂并发目标厂")["id"]
        target = headers(site.root_token, workspace)
        staged = preview(client, target, downloaded.content)
        engine = site.app.state.database_engine
        with engine.connect() as db:
            codes = db.scalars(select(PortableKey.code).where(
                PortableKey.workspace_id == site.id, PortableKey.kind == "guide",
                PortableKey.native_id.in_([document["guide_id"], ordinary.json()["guide_id"]]),
            )).all()
        assert len(codes) == 2 and set(codes) <= set(planned_codes(staged)) and not staged["conflicts"]
        history = f"{HISTORY}/{staged['id']}"
        before = client.get(history, headers=target)
        assert_status(before, 200)

        source_written, finish_source = Event(), Event()
        source_pid: int | None = None

        def pause_before_source_commit(connection: Connection, _cursor, statement: str, *_args) -> None:
            nonlocal source_pid
            if statement.startswith("UPDATE exploration_document_purpose "):
                source_pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                source_written.set()
                assert finish_source.wait(15), "未放行源厂用途变更提交"

        event.listen(engine, "after_cursor_execute", pause_before_source_commit)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                change = pool.submit(client.put, f"{original.url}/purpose", headers=manager, json={
                    "purpose": "contract", "version": original.version, "reviewed": True,
                })
                try:
                    assert source_written.wait(10) and source_pid is not None, "源厂未写入待提交的用途变更"
                    applying = pool.submit(apply, client, target, staged)
                    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
                        deadline = monotonic() + 5
                        while True:
                            blockers = observer.execute(WAITERS, {"holder": source_pid}).all()
                            if blockers or applying.done():
                                break
                            assert monotonic() < deadline, "应用未进入源厂锁等待或结束"
                            sleep(0.01)
                finally:
                    finish_source.set()
                changed, applied = change.result(timeout=10), applying.result(timeout=10)
        finally:
            event.remove(engine, "after_cursor_execute", pause_before_source_commit)

        Scenario.trace("source.contract", changed)
        Scenario.trace("target.apply", applied)
        print(f"PG 源厂事务 {source_pid}，目标等待链 {blockers}", flush=True)
        assert_status(changed, 204)
        assert_status(applied, 409)
        assert blockers, "必须观测到独立目标应用等待未提交的源厂变更"
        assert set(applied.json()) == {"detail"}
        assert all(value not in applied.text for value in [*codes, SOP_NAME, SOP_LINE])
        after = client.get(history, headers=target)
        assert_status(after, 200)
        assert after.json() == before.json()
        with engine.connect() as db:
            for model in (LocalReview, Asset, PortableKey):
                assert db.scalar(select(func.count()).select_from(model).where(model.workspace_id == workspace)) == 0
        audit = client.get(AUDIT_LOGS, headers=target)
        assert_status(audit, 200)
        request_id = applied.headers["X-Request-ID"]
        rows = [row for row in audit.json() if row["request_id"] == request_id]
        assert len(rows) == 1 and rows[0]["action"] == "transfer.denied"
        assert rows[0]["resource_id"] is None and rows[0]["diff"] is None
