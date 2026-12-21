"""AC-03 一次 POST 的瞬态取连接故障与现势权限契约。"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event
from time import monotonic

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import PoolProxiedConnection
from test_04b_qa_security_contract import PublicResponse, assert_status, questions, stream_answer
from test_knowledge_library_contract import SPACES, LibraryUsers, library_users, provision_library
from test_system_contract import JsonObject, ObjectId, OpenClient

from evals.rag.replay import Replay, replay_model
from tests.knowledge_qa_support import citation_url, question_url
from tests.test_qa_inline_identifiers import upload_line

SOURCE = "复核工单 RT-2741 的封签编号为 MK-4917。"
MARKER = "MK-4917"
CONTROL = "RT-2741 的封签编号是什么？"
QUESTION = "请查 RT-2741 的封签编号。"
inject_pool_timeout = ContextVar("inject_pool_timeout", default=False)


@dataclass
class PoolFault:
    failures: int
    pause: bool = False
    entered: Event = field(default_factory=Event)
    resume: Event = field(default_factory=Event)
    misses: int = 0
    checkouts: int = 0
    first_traffic: tuple[int, int] | None = None
    first_timeout_ms: float | None = None
    post_started: float = 0

    def install(
        self, users: LibraryUsers, upstream: Replay, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = users.client.app
        assert isinstance(app, FastAPI)
        pool = app.state.database_engine.pool
        connect = pool.connect

        def checkout() -> PoolProxiedConnection:
            if not inject_pool_timeout.get():
                return connect()
            if self.misses < self.failures:
                if self.misses == 0:
                    self.first_traffic = model_counts(upstream)
                self.misses += 1
                self.entered.set()
                if self.pause and not self.resume.wait(3):
                    pytest.fail("独立会话未在取连接门闩内完成变更", pytrace=False)
                if self.misses == 1:
                    self.first_timeout_ms = (monotonic() - self.post_started) * 1000
                raise PoolTimeout("合成测试：池暂时无可用连接")
            connection = connect()
            self.checkouts += 1
            return connection

        monkeypatch.setattr(pool, "connect", checkout)

    def post(self, users: LibraryUsers, *, stream: bool = False) -> PublicResponse:
        # 故障只跟随本次 HTTP 请求，独立管理会话和后台索引使用真实连接。
        self.post_started = monotonic()
        active = inject_pool_timeout.set(True)
        try:
            return users.client.post(
                questions(users.space_id, stream),
                headers=users.parent.auth,
                json={"question": QUESTION},
            )
        finally:
            inject_pool_timeout.reset(active)


@pytest.fixture
def retry_case(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[LibraryUsers, ObjectId, Replay]]:
    with replay_model() as upstream:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        monkeypatch.setenv("WORKER_EMBEDDING_ENABLED", "false")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            document, _ = upload_line(users, "复核封签.md", SOURCE)
            yield users, document, upstream


def assert_saved(users: LibraryUsers, document: ObjectId, record: JsonObject) -> None:
    citations = record["citations"]
    if len(citations) != 1 or MARKER not in record["answer"]:
        pytest.fail("已授权答复缺少预期正文或唯一引用", pytrace=False)
    citation = citations[0]
    response = users.client.get(
        citation_url(users.space_id, record, citation), headers=users.parent.auth
    )
    assert_status(response, 200)
    source = response.json()
    if (
        source["document_id"] != document
        or MARKER not in source["excerpt"]
        or source["page_no"] != 1
    ):
        pytest.fail("引用未指向获准原文锚点", pytrace=False)
    detail = users.client.get(question_url(users.space_id, record), headers=users.parent.auth)
    assert_status(detail, 200)
    if detail.json() != record:
        pytest.fail("公开历史详情与保存结果不一致", pytrace=False)


def history_ids(users: LibraryUsers) -> list[ObjectId]:
    response = users.client.get(questions(users.space_id), headers=users.parent.auth)
    assert_status(response, 200)
    return [record["id"] for record in response.json()]


def control(users: LibraryUsers, document: ObjectId, *, stream: bool = False) -> ObjectId:
    response = users.client.post(
        questions(users.space_id, stream),
        headers=users.parent.auth,
        json={"question": CONTROL},
    )
    assert_status(response, 200 if stream else 201)
    record = stream_answer(response) if stream else response.json()
    assert_saved(users, document, record)
    return record["id"]


def model_counts(upstream: Replay) -> tuple[int, int]:
    return len(upstream.embeddings), len(upstream.formats)


def record_effects(
    record_property: Callable[[str, object], None],
    fault: PoolFault,
    response: PublicResponse,
    before: tuple[int, int],
    after: tuple[int, int],
    history_rows: int,
) -> None:
    for name, value in {
        "pool_timeouts": fault.misses,
        "first_timeout_since_post_ms": fault.first_timeout_ms,
        "real_checkouts": fault.checkouts,
        "http_status": response.status_code,
        "outbound_embeddings": after[0] - before[0],
        "outbound_generation": after[1] - before[1],
        "history_rows": history_rows,
    }.items():
        record_property(name, value)
    # 含 HTTP 入口开销的保守上界，仅证明注入未先耗尽 R27 的 2 秒预算。
    assert fault.first_timeout_ms is not None and 0 <= fault.first_timeout_ms < 2000


@pytest.mark.parametrize("stream", [False, True], ids=["sync", "sse"])
def test_ac03_first_pool_timeout_recovers_with_one_saved_answer(
    retry_case: tuple[LibraryUsers, ObjectId, Replay],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    stream: bool,
) -> None:
    users, document, upstream = retry_case
    prior_id = control(users, document, stream=stream)
    before = model_counts(upstream)
    fault = PoolFault(failures=1)
    fault.install(users, upstream, monkeypatch)

    response = fault.post(users, stream=stream)
    history = history_ids(users)
    after = model_counts(upstream)
    record_effects(record_property, fault, response, before, after, len(history))
    assert fault.misses == 1
    assert fault.first_traffic == before
    assert_status(response, 200 if stream else 201)
    assert fault.checkouts > 0
    assert after[0] - before[0] <= 1
    assert after[1] - before[1] == 1
    record = stream_answer(response) if stream else response.json()
    if record["question"] != QUESTION:
        pytest.fail("保存结果未对应本次请求", pytrace=False)
    assert_saved(users, document, record)
    assert history == [record["id"], prior_id]


def test_ac03_pool_timeout_rechecks_revoked_space_before_retry(
    retry_case: tuple[LibraryUsers, ObjectId, Replay],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    users, document, upstream = retry_case
    prior_id = control(users, document)
    before = model_counts(upstream)
    fault = PoolFault(failures=1, pause=True)
    fault.install(users, upstream, monkeypatch)
    space = f"{SPACES}/{users.space_id}"
    history = questions(users.space_id)

    # 独立管理客户端在目标请求未取得连接时提交成员撤权。
    with closing(TestClient(users.client.app)) as administration, ThreadPoolExecutor(1) as worker:
        membership = administration.get(f"{space}/members", headers=users.admin)
        assert_status(membership, 200)
        original = membership.json()
        assert users.parent.id in original["member_ids"]
        kept = [user_id for user_id in original["member_ids"] if user_id != users.parent.id]
        pending = worker.submit(fault.post, users)
        try:
            assert fault.entered.wait(3), "本次 HTTP 没有抵达取连接故障"
            assert (fault.misses, fault.checkouts) == (1, 0)
            assert model_counts(upstream) == before
            change = administration.put(
                space,
                headers=users.admin,
                json={**original, "member_ids": kept},
            )
            assert_status(change, 200)
            blocked_history = users.client.get(f"{history}/{prior_id}", headers=users.parent.auth)
            record_property("revoked_history_http_status", blocked_history.status_code)
            assert_status(blocked_history, 404)
            if MARKER in blocked_history.text:
                pytest.fail("撤权后的历史拒绝包含已撤权资料", pytrace=False)
        finally:
            fault.resume.set()
        response = pending.result(timeout=5)

        # 恢复后回读，避免 ACL 隐藏了错误写入。
        restored = administration.put(
            space,
            headers=users.admin,
            json={"name": original["name"], "member_ids": original["member_ids"]},
        )
        assert_status(restored, 200)

    restored_rows = history_ids(users)
    after = model_counts(upstream)
    record_effects(record_property, fault, response, before, after, len(restored_rows))
    assert fault.misses == 1
    assert after == before
    assert restored_rows == [prior_id]
    if MARKER in response.text:
        pytest.fail("故障后回执泄露撤权资料", pytrace=False)
    assert_status(response, 404)
    assert fault.checkouts > 0


def test_ac03_persistent_pool_timeout_stops_after_at_most_one_retry(
    retry_case: tuple[LibraryUsers, ObjectId, Replay],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    users, document, upstream = retry_case
    prior_id = control(users, document)
    before = model_counts(upstream)
    fault = PoolFault(failures=3)
    fault.install(users, upstream, monkeypatch)

    response = fault.post(users)
    history = history_ids(users)
    after = model_counts(upstream)
    record_effects(record_property, fault, response, before, after, len(history))
    assert 1 <= fault.misses <= 2
    assert fault.first_traffic == before
    assert fault.checkouts == 0
    assert after == before
    assert history == [prior_id]
    if MARKER in response.text:
        pytest.fail("池持续不可用时回执包含资料", pytrace=False)
    assert_status(response, 409, 503)
