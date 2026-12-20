from datetime import timedelta
from os import environ
from time import monotonic, sleep

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.infra.worker_queue import Claim, Queue, Task, enqueue, ticks, utc_now
from app.modules.knowledge.qa_models import IndexedDocument
from app.modules.knowledge.recognition_queue import execute_recognition
from app.modules.knowledge.review_models import RecognitionJob
from app.worker import execute
from tests.knowledge_qa_support import recognized, upload_original
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_knowledge_library_contract import create_space
from tests.test_system_contract import API, assert_status, create_workspace, headers, login


def _claim(queue: Queue, *, kinds: tuple[str, ...] | None = None) -> Claim:
    claim = queue.claim(kinds=kinds)
    assert claim is not None
    return claim


@pytest.mark.slow
@pytest.mark.parametrize(("suffix", "same_millisecond"), [("md", True), ("txt", False)])
def test_recognition_successor_keeps_its_turn_and_retries_in_normal_order(
    prepared_admin_client: PreparedAdminClient,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    same_millisecond: bool,
) -> None:
    # 只在这个用例用生产领取入口逐步驱动 Worker，避免测试依赖线程恰巧醒来。
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with prepared_admin_client() as (client, token):
        workspace_id = create_workspace(client, token, "handoff", "识别索引队列")["id"]
        other_id = create_workspace(client, token, "another-lane", "另一工作空间")["id"]
        auth = headers(token, workspace_id)
        space_id = create_space(client, auth, "合成识别资料", [])
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        queue = Queue(factory)
        ready = utc_now() - timedelta(seconds=1)
        with factory.begin() as db:
            timer = enqueue(db, workspace_id, "datasource_sync", {"plan_id": 7}, now=ready)
            elsewhere = enqueue(db, other_id, "datasource_sync", {"plan_id": 8}, now=ready)
        document_id = upload_original(
            client, auth, space_id, f"识别样例.{suffix}",
            "订单编号：OD-2021\n交付数量：85 件".encode(), scope_type="COMPANY",
        )
        with factory.begin() as db:
            job = db.get_one(RecognitionJob, document_id)
            parent = db.get_one(Task, job.worker_task_id)
            parent.available_at = ticks(ready)
            later = ready if same_millisecond else ready + timedelta(milliseconds=1)
            first_scan = enqueue(db, workspace_id, "recognize", {"document_id": 41}, now=later)
            second_scan = enqueue(db, workspace_id, "recognize", {"document_id": 42}, now=later)
            backfill = enqueue(db, workspace_id, "index_recognition", {"document_id": 43}, now=later)
            parent_id = parent.id

        original = _claim(queue, kinds=("recognize",))
        assert original.id == parent_id
        assert queue.claim(kinds=("recognize", "index_recognition")) is None
        execute_recognition(app, queue, original)
        with factory() as db:
            assert db.get_one(RecognitionJob, document_id).status == "READY"
            assert db.get_one(Task, parent_id).state == "SUCCEEDED"

        foreign = _claim(queue)
        assert foreign.id == elsewhere and queue.succeed(foreign)
        scheduled = _claim(queue)
        assert scheduled.id == timer and queue.succeed(scheduled)
        successor = _claim(queue)
        assert (successor.kind, successor.payload["document_id"]) == ("index_recognition", document_id)
        assert successor.payload["recognition_id"] == parent_id
        retry_started = ticks(utc_now())
        assert queue.fail(successor, "合成瞬时失败", retryable=True)
        with factory() as db:
            retry_at = db.get_one(Task, successor.id).available_at
        assert retry_at >= retry_started + 500
        for next_id in (first_scan, second_scan, backfill):
            next_claim = _claim(queue)
            assert next_claim.id == next_id and queue.succeed(next_claim)
        # 等真实退避时间到期后再领取，期间保持同一数据库和 Worker 队列。
        sleep(max(0, (retry_at - ticks(utc_now())) / 1000))
        retried = _claim(queue)
        assert retried.id == successor.id and retried.attempt == 2
        assert not queue.succeed(successor)
        assert queue.succeed(retried)
        assert queue.claim() is None


@pytest.mark.slow
def test_native_sandbox_terms_before_scans_and_again_after_all_indexes(
    prepared_admin_client: PreparedAdminClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not all(environ.get(key) for key in ("OCR_PYTHON", "OCR_MODELS_DIR")):
        pytest.skip("需要锁定原生 OCR 运行时")
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with prepared_admin_client() as (client, token):
        created = client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(token), json={"code": "index-handoff"},
        )
        assert_status(created, 201)
        case = created.json()
        workspace_id = case["workspace"]["id"]
        accounts = {entry["role"]: entry for entry in case["accounts"]}
        chair, sales = tuple(
            headers(
                login(client, accounts[role]["username"], accounts[role]["initial_password"])["access_token"],
                workspace_id,
            )
            for role in ("老板", "销售专员")
        )
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        queue = Queue(factory, lease_seconds=120)
        documents = case["document_ids"]
        question_path = f"{API}/knowledge/spaces/{case['knowledge_space_id']}/questions"
        question = "HX-HT001 客户签收对账核对多少件？"

        for code in ("terms", "red_seal", "price"):
            for kind in ("recognize", "index_recognition"):
                claim = _claim(queue, kinds=("recognize", "index_recognition"))
                assert (claim.kind, claim.payload["document_id"]) == (kind, documents[code])
                started = monotonic()
                execute(app, queue, claim)
                print(f"QUEUE {code} {kind} {(monotonic() - started):.3f}s")
                with factory() as db:
                    assert db.get_one(Task, claim.id).state == "SUCCEEDED"
            if code == "terms":
                with factory() as db:
                    assert all(db.get_one(RecognitionJob, documents[scan]).status == "QUEUED"
                               for scan in ("red_seal", "price"))
                early = client.post(question_path, headers=chair, json={"question": question})
                assert_status(early, 201)
                assert {row["document_id"] for row in early.json()["citations"]} == {documents["terms"]}

        for doc_id in documents.values():
            assert recognized(client, chair, doc_id)["status"] == "READY"
        with factory() as db:
            for doc_id, recognition_id in db.execute(
                select(IndexedDocument.document_id, IndexedDocument.recognition_id).where(
                    IndexedDocument.document_id.in_(documents.values())
                )
            ):
                assert db.get_one(RecognitionJob, doc_id).worker_task_id == recognition_id
            assert set(db.scalars(select(IndexedDocument.document_id))) == set(documents.values())

        late = client.post(question_path, headers=chair, json={"question": question})
        refusal = client.post(
            question_path, headers=sales, json={"question": "HX-HT002 保密结算底价是多少？"},
        )
        assert_status(refusal, 201)
        assert refusal.json()["citations"] == []
        assert "765.43" not in refusal.json()["answer"]
        assert_status(late, 201)
        assert {row["document_id"] for row in late.json()["citations"]} == {documents["terms"]}
