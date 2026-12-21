"""确认后端正式入口的草案冲突与并发效果。"""

import asyncio
import os
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import dumps
from threading import Barrier, Event
from typing import Any, cast

import anyio
import pytest
import test_mcp_fde_contract as contract
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.sse import sse_client
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session
from test_mcp_enterprise_contract import Case, serve_http, wait_for_knowledge_fixture

from app.core.policy import PermissionContext, WebContext, require_fde_admin
from app.infra.raw_warehouse import RawWorkspace
from app.modules.fde_checklist.service import ARCHIVE_NAMESPACE
from app.modules.ingestion.models import IngestionBatch
from app.modules.knowledge.attachment_transfer import TransferInput
from app.modules.knowledge.qa_models import AttachmentTransfer
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.service import NAMESPACE
from app.modules.mcp_server.models import FdeToken
from app.modules.system.models import AuditLog, utc_now
from tests.test_knowledge_upload_atomicity import short_upload_session
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import assert_status

case = contract.case
local_model = contract.local_model


def submit_proposal(case: Case, kind: str, arguments: contract.JsonObject) -> contract.JsonObject:
    token = contract.issue_fde(case)
    app = case.client.app
    assert isinstance(app, FastAPI)
    isolate_acl_worker = kind == "acl" and app.state.database_engine.dialect.name == "sqlite"
    if isolate_acl_worker:
        # 原件识别就绪后，索引仍可能在共享的 SQLite 文件上写入。
        wait_for_knowledge_fixture(case)

    async def submit(origin: str) -> contract.JsonObject:
        async with contract.fde_session(origin, token) as session:
            return await contract.direct(session, contract.DRAFT_TOOLS[kind], arguments)

    with serve_http(sqlite_inline_worker=False if isolate_acl_worker else None) as origin:
        return asyncio.run(submit(origin))


@pytest.mark.case_account_logins("ALL")
def test_fde_draft_history_filters_before_count_and_page(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    drafts = [submit_proposal(case, "mapping", scenario.arguments) for _ in range(3)]
    ids = [row["id"] for row in drafts]
    path = contract.DRAFTS
    for key, decision in zip(ids, ("confirm", "reject"), strict=False):
        assert_status(case.client.post(f"{path}/{key}/{decision}", headers=case.admin), 200)
    pending = case.client.get(path, headers=case.admin)
    assert_status(pending, 200)
    assert [row["id"] for row in pending.json()] == ids[2:]
    page = case.client.get(path, headers=case.admin, params={"status": "all", "limit": 2})
    assert_status(page, 200)
    assert page.headers["X-Total-Count"] == "3"
    assert [row["status"] for row in page.json()] == ["PENDING", "REJECTED"]

    approved = contract.read(case.client, case.admin, f"{path}/{ids[0]}")
    for query in (
        {"status": "CONFIRMED", "offset": 1},
        {
            "status": "all",
            "from": approved["created_at"],
            "to": approved["created_at"],
            "offset": 1,
        },
    ):
        empty = case.client.get(path, headers=case.admin, params=query)
        assert_status(empty, 200)
        assert empty.json() == []
        assert empty.headers["X-Total-Count"] == "1"
    other = case.client.get(path, headers=case.other_admin, params={"status": "all"})
    assert_status(other, 200)
    assert other.json() == []
    assert other.headers["X-Total-Count"] == "0"
    assert_status(
        case.client.get(path, headers=case.users["ALL"].auth, params={"status": "all"}), 403
    )


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_draft_read_and_idempotent_decision_recheck_revoked_web_session(
    case: Case, method: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = contract.mapping_draft(case)
    draft = submit_proposal(case, "mapping", scenario.arguments)
    path = f"{contract.DRAFTS}/{draft['id']}"
    assert_status(case.client.post(f"{path}/reject", headers=case.admin), 200)
    assert contract.read(case.client, case.admin, path)["status"] == "REJECTED"
    if method == "POST":
        path += "/reject"
        assert_status(case.client.post(path, headers=case.admin), 200)

    entered, release = Event(), Event()

    def pause_after_auth(context: WebContext) -> PermissionContext:
        authorized = require_fde_admin(context)
        entered.set()
        assert release.wait(7), "应用未收到测试会话注销完成的信号"
        return authorized

    app = case.client.app
    assert isinstance(app, FastAPI)
    monkeypatch.setitem(app.dependency_overrides, require_fde_admin, pause_after_auth)
    with ThreadPoolExecutor(max_workers=1) as threads:
        pending = threads.submit(case.client.request, method, path, headers=case.admin)
        try:
            assert entered.wait(7), "草案入口未完成首次授权"
            logout = case.client.post(f"{contract.API}/auth/logout", headers=case.admin)
            assert_status(logout, 204)
        finally:
            release.set()
        response = pending.result(timeout=7)
    assert_status(response, 401)
    assert response.headers.get("WWW-Authenticate") == "Bearer"
    assert "arguments" not in response.json()


@pytest.mark.case_account_logins("ALL")
def test_mapping_draft_cannot_replace_a_mapping_activated_after_submission(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    draft = submit_proposal(case, "mapping", scenario.arguments)
    activation = f"{contract.MAPPINGS}/versions"
    updated = case.client.post(activation, headers=case.admin, json=scenario.arguments["mapping"])
    assert_status(updated, 201)
    expected = scenario.current()

    detail_path = f"{contract.DRAFTS}/{draft['id']}"
    assert_status(case.client.post(f"{detail_path}/confirm", headers=case.admin), 409)
    assert contract.read(case.client, case.admin, detail_path)["status"] == "PENDING"
    assert scenario.current() == expected


@pytest.mark.case_account_logins("ALL")
def test_parallel_web_confirmations_apply_one_mapping_version(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    draft = submit_proposal(case, "mapping", scenario.arguments)
    detail_path = f"{contract.DRAFTS}/{draft['id']}"
    simultaneous = Barrier(2, timeout=10)

    def confirm() -> int:
        simultaneous.wait()
        return case.client.post(f"{detail_path}/confirm", headers=case.admin).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(confirm)
        second = workers.submit(confirm)
        responses = (first.result(), second.result())

    assert 200 in responses and set(responses) <= {200, 409}
    assert contract.read(case.client, case.admin, detail_path)["status"] == "CONFIRMED"
    scenario.check_effect()
    assert (
        len(
            [
                row
                for row in contract.audit(case)
                if row["action"] == "mcp.fde.draft.confirm" and row["resource_id"] == draft["id"]
            ]
        )
        == 1
    )


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立事务并行删除转存源",
)
@pytest.mark.parametrize("entry", ["web", "draft"])
def test_transfer_distinguishes_removed_source_from_missing_object(
    case: Case, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    scenario = contract.transfer_draft(case)
    body = dict(scenario.arguments)
    attachment = f"{contract.ATTACHMENTS}/{body['attachment_id']}"
    draft_path = None
    if entry == "draft":
        draft = submit_proposal(case, "transfer", body)
        draft_path = f"{contract.DRAFTS}/{draft['id']}"
        path, body = f"{draft_path}/confirm", {}
    else:
        path = f"{attachment}/transfer"
        body.pop("attachment_id")
    storage = cast(FastAPI, case.client.app).state.storage_provider
    get = storage.get
    removed = False

    def missing(namespace: str, workspace: str | int, key: str) -> bytes:
        if namespace != ARCHIVE_NAMESPACE:
            return get(namespace, workspace, key)
        if removed:
            assert_status(case.client.delete(attachment, headers=case.admin), 204)
            return get(namespace, workspace, key)
        raise FileNotFoundError

    monkeypatch.setattr(storage, "get", missing)
    assert_status(case.client.post(path, headers=case.admin, json=body), 503)
    removed = True
    assert_status(case.client.post(path, headers=case.admin, json=body), 404)
    assert scenario.current() == [[], [], []]
    if draft_path:
        assert contract.read(case.client, case.admin, draft_path)["status"] == "PENDING"
    assert not any(row["action"] == "knowledge.document.transfer" for row in contract.audit(case))


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_transfer_draft_never_reuses_a_deleted_attachment(case: Case) -> None:
    space = contract.enterprise_space(case)
    item = contract.read(case.client, case.admin, contract.CHECKLISTS)["items"][0]
    attachments = f"{contract.ITEMS}/{item['id']}/attachments"

    def upload(name: str) -> int:
        response = case.client.post(
            attachments,
            headers=case.admin,
            files={"file": (name, contract.ORIGINAL, "application/pdf")},
        )
        assert_status(response, 201)
        return response.json()["id"]

    attachment = upload("原待转存材料.pdf")
    draft = submit_proposal(
        case,
        "transfer",
        {"attachment_id": attachment, "space_id": space, **contract.user_scope(case)},
    )
    assert_status(
        case.client.delete(f"{contract.ATTACHMENTS}/{attachment}", headers=case.admin), 204
    )
    upload("替换后的内部资料.pdf")
    path = f"{contract.DRAFTS}/{draft['id']}"
    assert_status(case.client.post(f"{path}/confirm", headers=case.admin), 404, 409)
    assert contract.read(case.client, case.admin, path)["status"] == "PENDING"
    assert contract.read_list(case.client, case.admin, f"{contract.SPACES}/{space}/documents") == []


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PG 事务确认草案竞争",
)
def test_transfer_draft_rejected_during_source_read_never_writes_target(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = contract.transfer_draft(case)
    draft = submit_proposal(case, "transfer", scenario.arguments)
    path = f"{contract.DRAFTS}/{draft['id']}"
    storage = cast(FastAPI, case.client.app).state.storage_provider
    get, put = storage.get, storage.put
    writes: list[str] = []

    def reject_during_read(namespace: str, workspace: str | int, key: str) -> bytes:
        original = get(namespace, workspace, key)
        if namespace == ARCHIVE_NAMESPACE:
            rejected = case.client.post(f"{path}/reject", headers=case.admin)
            assert_status(rejected, 200)
        return original

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str) -> str:
        writes.append(key)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "get", reject_during_read)
    monkeypatch.setattr(storage, "put", observe_put)
    assert_status(case.client.post(f"{path}/confirm", headers=case.admin), 409)
    assert writes == []
    assert contract.read(case.client, case.admin, path)["status"] == "REJECTED"
    space = scenario.arguments["space_id"]
    assert contract.read_list(case.client, case.admin, f"{contract.SPACES}/{space}/documents") == []
    assert [
        row["action"] for row in contract.audit(case)
        if row["resource_id"] == draft["id"] and row["action"].startswith("mcp.fde.draft.")
    ].count("mcp.fde.draft.reject") == 1


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要真实 PostgreSQL 转存事务",
)
@pytest.mark.parametrize("point", ["valid", "before_put", "during_put"])
def test_transfer_draft_verifies_jwt_at_storage_boundaries(
    case: Case, monkeypatch: pytest.MonkeyPatch, point: str,
) -> None:
    scenario = contract.transfer_draft(case)
    draft = submit_proposal(case, "transfer", scenario.arguments)
    path = f"{contract.DRAFTS}/{draft['id']}"
    api = cast(FastAPI, case.client.app)
    headers, expire = short_upload_session(api, case.admin, monkeypatch)
    storage = api.state.storage_provider
    get, put = storage.get, storage.put
    puts: list[str] = []

    def on_get(namespace: str, workspace: str | int, key: str) -> bytes:
        content = get(namespace, workspace, key)
        if point == "before_put" and namespace == ARCHIVE_NAMESPACE:
            expire()
        return content

    def on_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str) -> str:
        puts.append(key)
        reference = put(namespace, workspace, key, data, **kwargs)
        if point == "during_put":
            expire()
        return reference

    monkeypatch.setattr(storage, "get", on_get)
    monkeypatch.setattr(storage, "put", on_put)
    result = case.client.post(f"{path}/confirm", headers=headers)
    assert_status(result, 200 if point == "valid" else 401)
    assert len(puts) == (0 if point == "before_put" else 1)
    assert contract.read(case.client, case.admin, path)["status"] == (
        "CONFIRMED" if point == "valid" else "PENDING"
    )
    space = scenario.arguments["space_id"]
    assert len(contract.read_list(case.client, case.admin, f"{contract.SPACES}/{space}/documents")) == int(
        point == "valid"
    )
    decisions = [
        row for row in contract.audit(case)
        if row["resource_id"] == draft["id"] and row["action"] == "mcp.fde.draft.confirm"
    ]
    assert len(decisions) == int(point == "valid")
    if point != "valid":
        with api.state.session_factory() as db:
            assert db.scalars(select(RecognitionJob.document_id)).all() == []
            assert db.scalars(select(AuditLog.id).where(AuditLog.action == "knowledge.document.upload")).all() == []
    if point == "during_put":
        (key,) = puts
        with pytest.raises(FileNotFoundError):
            get(NAMESPACE, case.workspace, key)


def test_parallel_distinct_mapping_drafts_respect_the_same_active_version(case: Case) -> None:
    scenario = contract.mapping_draft(case)
    drafts = [submit_proposal(case, "mapping", scenario.arguments) for _ in range(2)]
    simultaneous = Barrier(2, timeout=10)

    def confirm(draft: contract.JsonObject) -> int:
        simultaneous.wait()
        path = f"{contract.DRAFTS}/{draft['id']}/confirm"
        return case.client.post(path, headers=case.admin).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(confirm, drafts)) == [200, 409]
    scenario.check_effect()


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_transfer_draft_detects_changes_to_an_existing_document_acl(case: Case) -> None:
    scenario = contract.transfer_draft(case)
    first = submit_proposal(case, "transfer", scenario.arguments)
    second = submit_proposal(case, "transfer", scenario.arguments)
    applied = case.client.post(f"{contract.DRAFTS}/{first['id']}/confirm", headers=case.admin)
    assert_status(applied, 200)
    document_id = applied.json()["applied_document_id"]
    changed = case.client.put(
        contract.document_url(document_id, "acl"),
        headers=case.admin,
        json={"scope_type": "UNSET"},
    )
    assert_status(changed, 204)
    pending = f"{contract.DRAFTS}/{second['id']}"
    assert_status(case.client.post(f"{pending}/confirm", headers=case.admin), 409)
    assert contract.read(case.client, case.admin, pending)["status"] == "PENDING"


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_large_http_raw_batch_replay_returns_the_original_receipt(case: Case) -> None:
    csv = (
        "raw_no,note\n" + "".join(f"{index}," + "a" * 43_000 + "\n" for index in range(80))
    ).encode()
    encoded = b64encode(csv).decode()
    assert len(encoded) > 4 * 1024 * 1024
    payload = {
        "items": [
            {
                "filename": "large-ledger.csv",
                "source_system": "合成离线台账",
                "target_table": "raw_fde_large_receipt",
                "doc_no_column": "raw_no",
                "content_base64": encoded,
            }
        ]
    }
    token = contract.issue_fde(case)

    async def verify(origin: str) -> None:
        with anyio.fail_after(90):
            # 此用例实际跨对象存储写入大文件，沿用官方客户端并给予独立的传输时限。
            async with (
                sse_client(
                    origin + contract.FDE_SSE, headers=token.auth(), timeout=30, sse_read_timeout=60
                ) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                first = await contract.direct(session, contract.LOAD_BATCH, payload)
                second = await contract.direct(session, contract.LOAD_BATCH, payload)
                assert first == second
                assert not first["failed"]
                (receipt,) = first["items"]
                assert receipt["row_count"] == 80

    with serve_http() as origin:
        asyncio.run(verify(origin))
    stored = contract.read_list(case.client, case.admin, contract.BATCHES)
    assert len([row for row in stored if row["target_table"] == "raw_fde_large_receipt"]) == 1


@pytest.mark.case_account_logins()
def test_raw_receipt_resumes_after_a_transient_archive_failure(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = cast(FastAPI, case.client.app)
    storage = type(api.state.storage_provider)
    real_put = storage.put
    interrupted = Event()

    def put_once(provider: Any, namespace: str, *args: Any, **kwargs: Any) -> str:
        if namespace == "raw-uploads" and interrupted.is_set():
            interrupted.clear()
            raise OSError("合成对象存储短时不可用")
        return real_put(provider, namespace, *args, **kwargs)

    monkeypatch.setattr(storage, "put", put_once)
    target = "raw_fde_resumed"
    content = b64encode(b"raw_no,quantity\nR-1,7\nR-2,11\n").decode()
    payload = {
        "items": [
            {
                "filename": "recovered-ledger.csv",
                "source_system": "合成离线台账",
                "target_table": target,
                "doc_no_column": "raw_no",
                "content_base64": content,
            }
        ]
    }
    token = contract.issue_fde(case)

    async def verify(origin: str) -> int:
        async with contract.fde_session(origin, token) as session:
            first = await contract.direct(session, contract.LOAD_BATCH, payload)
            batch_id = first["items"][0]["batch_id"]
            # 保留归档和原始行，仅模拟元数据库未确认完成的现场。
            with api.state.session_factory() as db:
                row = db.get(IngestionBatch, batch_id)
                assert row is not None
                row.status = "processing"
                row.row_count = 0
                row.storage_key = None
                db.commit()
            interrupted.set()
            failed = await contract.direct(session, contract.LOAD_BATCH, payload)
            assert failed["items"] == []
            assert failed["failed"] == [{"index": 1, "batch_id": batch_id, "status": "processing"}]
            resumed = await contract.direct(session, contract.LOAD_BATCH, payload)
            assert resumed == first
            return batch_id

    with serve_http() as origin:
        batch_id = asyncio.run(verify(origin))
    receipt = contract.read(case.client, case.admin, f"{contract.BATCHES}/{batch_id}")
    assert receipt["status"] == "completed" and receipt["row_count"] == 2
    with api.state.session_factory() as db:
        raw = RawWorkspace(db.connection(), case.workspace)
        assert len(list(raw.rows("raw_fde_resumed", ("raw_doc_no",), (batch_id,)))) == 2


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PG 撤权与同键并发",
)
@pytest.mark.parametrize("boundary", ["before_archive", "after_archive", "concurrent_replay"])
def test_raw_archive_rechecks_token_and_keeps_only_the_successful_attempt(
    case: Case, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    api = cast(FastAPI, case.client.app)
    storage = type(api.state.storage_provider)
    original_put, original_commit = storage.put, Session.commit
    token = contract.issue_fde(case)
    target = "raw_fde_archive_boundary"
    input_bytes = b"raw_no,quantity\nR-1,7\nR-2,11\n"
    payload = {"items": [{
        "filename": "archive-boundary.csv",
        "source_system": "合成台账",
        "target_table": target,
        "doc_no_column": "raw_no",
        "content_base64": b64encode(input_bytes).decode(),
    }]}
    started, resume = Event(), Event()
    written: list[str] = []

    def revoke() -> None:
        with api.state.session_factory.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '750ms'"))
            active = db.get(FdeToken, token.id, with_for_update=True)
            assert active is not None
            active.revoked_at = utc_now()

    def commit_registration(db: Session) -> None:
        new_batch = any(
            isinstance(row, IngestionBatch) and row.target_table == target for row in db.new
        )
        original_commit(db)
        if new_batch and boundary == "before_archive":
            revoke()

    def observe_put(provider: Any, namespace: str, workspace: str | int, key: str,
                    data: bytes, **kwargs: str) -> str:
        if namespace == "raw-uploads":
            written.append(key)
            result = original_put(provider, namespace, workspace, key, data, **kwargs)
            if len(written) == 1:
                if boundary == "after_archive":
                    revoke()
                if boundary == "concurrent_replay":
                    started.set()
                    assert resume.wait(12)
            return result
        return original_put(provider, namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(Session, "commit", commit_registration)
    monkeypatch.setattr(storage, "put", observe_put)

    async def call(origin: str, credential: contract.Credential):
        async with contract.fde_session(origin, credential) as session:
            # 缓存调用的输出契约，避免已撤权后由客户端再发一个工具列表请求。
            await session.list_tools()
            return await session.call_tool(contract.LOAD_BATCH, payload)

    replay = None
    with serve_http() as origin:
        if boundary == "concurrent_replay":
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(lambda: asyncio.run(call(origin, token)))
                try:
                    assert started.wait(10)
                    active = contract.issue_fde(case)
                    replay = asyncio.run(call(origin, active))
                    assert not replay.isError and replay.structuredContent is not None
                    revoke()
                finally:
                    resume.set()
                rejected = pending.result(timeout=12)
        else:
            rejected = asyncio.run(call(origin, token))

    objects = api.state.storage_provider
    if boundary == "before_archive":
        assert written == []
    elif boundary == "after_archive":
        (attempt,) = written
        with pytest.raises(FileNotFoundError):
            objects.get("raw-uploads", case.workspace, attempt)
    else:
        rejected_key, winner = written
        assert rejected_key != winner
        with pytest.raises(FileNotFoundError):
            objects.get("raw-uploads", case.workspace, rejected_key)
        assert objects.get("raw-uploads", case.workspace, winner) == input_bytes
    assert rejected.isError

    with api.state.session_factory() as db:
        (batch,) = db.scalars(select(IngestionBatch).where(IngestionBatch.target_table == target)).all()
        successes = db.scalars(select(AuditLog.id).where(
            AuditLog.workspace_id == case.workspace, AuditLog.resource_id == batch.id,
            AuditLog.action == "ingestion.batch.completed",
        )).all()
        raw = RawWorkspace(db.connection(), case.workspace)
        if replay is None:
            assert batch.status == "processing" and batch.storage_key is None
            assert not successes and raw.receipt(target, batch.id) is None
        else:
            assert replay.structuredContent is not None
            (receipt,) = replay.structuredContent["items"]
            assert len(successes) == 1 and batch.status == "completed"
            assert receipt["batch_id"] == batch.id and receipt["storage_key"] == batch.storage_key
            assert raw.receipt(target, batch.id) == (2, None)


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要真实 PostgreSQL 的对象尝试登记",
)
@pytest.mark.parametrize("failure", ["lost_after_write", "late_after_empty_delete"])
def test_fde_archive_write_without_receipt_can_be_reconciled(
    case: Case, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    state = cast(FastAPI, case.client.app).state
    store = type(state.storage_provider)
    put, delete = store.put, store.delete
    written: list[str] = []
    deleted: list[str] = []
    target = "raw_fde_unconfirmed_archive"
    content = b"raw_no,quantity\nR-1,7\n"
    payload = {"items": [{
        "filename": "archive-retry.csv",
        "source_system": "合成台账",
        "target_table": target,
        "content_base64": b64encode(content).decode(),
    }]}
    token = contract.issue_fde(case)

    def place(provider: Any, namespace: str, workspace: str | int, key: str,
              data: bytes, **kwargs: str) -> str:
        if namespace != "raw-uploads":
            return put(provider, namespace, workspace, key, data, **kwargs)
        written.append(key)
        if len(written) == 1:
            if failure == "lost_after_write":
                put(provider, namespace, workspace, key, data, **kwargs)
            raise OSError("合成存储写入结果未知")
        return put(provider, namespace, workspace, key, data, **kwargs)

    def remove(provider: Any, namespace: str, workspace: str | int, key: str) -> None:
        if namespace == "raw-uploads":
            deleted.append(key)
            if len(deleted) == 1 and failure == "lost_after_write":
                raise OSError("合成首次清理中断")
        delete(provider, namespace, workspace, key)

    monkeypatch.setattr(store, "put", place)
    monkeypatch.setattr(store, "delete", remove)

    async def verify(origin: str) -> None:
        async with contract.fde_session(origin, token) as session:
            failed = await contract.direct(session, contract.LOAD_BATCH, payload)
            assert failed["items"] == []
            (failure_receipt,) = failed["failed"]
            (orphan,) = written
            with state.session_factory.begin() as db:
                if inspect(db.connection()).has_table("ingestion_fde_archive_attempt"):
                    db.execute(text("""
                        UPDATE ingestion_fde_archive_attempt SET retry_after=:due
                        WHERE batch_id=:batch
                    """), {"due": utc_now().replace(year=2000), "batch": failure_receipt["batch_id"]})
            if failure == "late_after_empty_delete":
                # 实际创建迟到的对象，验证前一次空删除没有抹掉可重试登记。
                put(state.storage_provider, "raw-uploads", case.workspace, orphan, content)
            completed = await contract.direct(session, contract.LOAD_BATCH, payload)
            replay = await contract.direct(session, contract.LOAD_BATCH, payload)
            (receipt,) = completed["items"]
            assert receipt["batch_id"] == failure_receipt["batch_id"]
            assert replay == completed and len(written) == 2
            with pytest.raises(FileNotFoundError):
                state.storage_provider.get("raw-uploads", case.workspace, orphan)
            assert state.storage_provider.get("raw-uploads", case.workspace, written[1]) == content
            assert deleted == [orphan, orphan]

    with serve_http() as origin:
        asyncio.run(verify(origin))


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_transfer_reuses_legacy_null_download_as_the_same_restricted_document(case: Case) -> None:
    scenario = contract.transfer_draft(case)
    attachment_id = scenario.arguments["attachment_id"]
    space_id = scenario.arguments["space_id"]
    settings = {key: value for key, value in scenario.arguments.items() if key != "attachment_id"}
    settings["allow_download"] = None
    original = case.client.post(
        f"{contract.ATTACHMENTS}/{attachment_id}/transfer", headers=case.admin, json=settings
    )
    assert_status(original, 201)
    document_id = original.json()["id"]
    contract.recognized(case.client, case.users["ALL"].auth, document_id)
    api = cast(FastAPI, case.client.app)
    with api.state.session_factory() as db:
        receipt = db.get(AttachmentTransfer, (attachment_id, space_id))
        assert receipt is not None
        legacy = TransferInput.model_validate(settings).model_dump(
            mode="json", exclude={"revision"}
        )
        receipt.settings_digest = sha256(dumps(legacy, sort_keys=True).encode()).hexdigest()
        db.commit()
    draft = submit_proposal(case, "transfer", {"attachment_id": attachment_id, **settings})
    result = case.client.post(f"{contract.DRAFTS}/{draft['id']}/confirm", headers=case.admin)
    assert_status(result, 200)
    assert result.json()["applied_document_id"] == document_id
    assert not contract.read(case.client, case.admin, contract.document_url(document_id, "acl"))[
        "allow_download"
    ]
