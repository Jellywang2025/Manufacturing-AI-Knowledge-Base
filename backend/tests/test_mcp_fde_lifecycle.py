"""确认后端正式入口的草案冲突与并发效果。"""

import asyncio
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast

import anyio
import test_mcp_fde_contract as contract
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.sse import sse_client
from test_mcp_enterprise_contract import Case, serve_http

from app.modules.ingestion.models import IngestionBatch
from tests.test_system_contract import assert_status

case = contract.case
local_model = contract.local_model


def submit_proposal(case: Case, kind: str, arguments: contract.JsonObject) -> contract.JsonObject:
    token = contract.issue_fde(case)

    async def submit(origin: str) -> contract.JsonObject:
        async with contract.fde_session(origin, token) as session:
            return await contract.direct(session, contract.DRAFT_TOOLS[kind], arguments)

    with serve_http() as origin:
        return asyncio.run(submit(origin))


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


def test_raw_receipt_resumes_after_warehouse_commit_without_duplicate_rows(case: Case) -> None:
    api = cast(FastAPI, case.client.app)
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
            # 保留归档和 DuckDB 原始行，仅模拟元数据库未确认完成的现场。
            with api.state.session_factory() as db:
                row = db.get(IngestionBatch, batch_id)
                assert row is not None
                row.status = "processing"
                row.row_count = 0
                row.storage_key = None
                db.commit()
            resumed = await contract.direct(session, contract.LOAD_BATCH, payload)
            assert resumed == first
            return batch_id

    with serve_http() as origin:
        batch_id = asyncio.run(verify(origin))
    receipt = contract.read(case.client, case.admin, f"{contract.BATCHES}/{batch_id}")
    assert receipt["status"] == "completed" and receipt["row_count"] == 2
    with api.state.duckdb_manager.connect(case.workspace, read_only=True) as duck:
        assert duck.execute(
            "SELECT count(*) FROM raw_fde_resumed WHERE ingest_batch_id = ?", [batch_id]
        ).fetchone() == (2,)
