"""视觉等待期间的裁决并发、权限复核及正式证据隔离。"""

from asyncio import Event as AsyncEvent
from asyncio import create_task, gather, sleep, wait_for
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from typing import Annotated

import pytest
from anyio.to_thread import current_default_thread_limiter
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_document_review_contract import (
    ReviewCase,
    published_library,  # noqa: F401 - 注册真实应用的合成资料夹具
    recognize,
    review_case,  # noqa: F401 - 注册复核人与已上传文件夹具
)
from test_knowledge_library_contract import user_access
from test_system_contract import EMPLOYEE_PASSWORD, assert_status

from app.infra.db import Database
from app.main import create_app
from app.modules.knowledge import preview
from app.modules.knowledge.recognition import OfflineOcr
from tests.sqlite_case_template import SQLITE_MEMORY_URL, SqliteCaseRestore

RULINGS = "/api/v1/ontology/rulings"
SYSTEM = "/api/v1/system"
HINT = "这是一条仅供人工核对的合成提示"


@pytest.fixture(params=("file", "memory"), autouse=True)
def sqlite_mode(
    request: pytest.FixtureRequest,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    sqlite_case_restore: SqliteCaseRestore,
) -> str:
    if request.param == "memory":
        monkeypatch.setenv("DATABASE_URL", SQLITE_MEMORY_URL)
        sqlite_case_restore.use_memory_seed = (
            request.node.get_closest_marker("recognized_review_input") is not None
        )
    return request.param


def revoke_manage(case: ReviewCase) -> None:
    people = case.client.get(f"{SYSTEM}/users", headers=case.admin)
    roles = case.client.get(f"{SYSTEM}/roles", headers=case.admin)
    assert_status(people, 200)
    assert_status(roles, 200)
    reviewer = next(row for row in people.json() if row["id"] == case.reviewer.id)
    role = next(row for row in roles.json() if row["id"] in reviewer["role_ids"])
    data = {name: role[name] for name in ("code", "name", "data_scope")}
    data["permissions"] = ["knowledge:read"]
    assert_status(
        case.client.put(f"{SYSTEM}/roles/{role['id']}", headers=case.admin, json=data), 200
    )


@pytest.mark.recognized_review_input
@pytest.mark.parametrize(
    ("stage", "change", "expected"),
    [
        ("original", None, 200),
        ("original", "source_error", 503),
        ("original", "source_error_revoked", 401),
        ("raster", None, 200),
        ("raster", "source_error", 404),
        ("raster", "source_error_revoked", 401),
        pytest.param("model", None, 200, marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
        ("model", "read", 404),
        ("model", "manage", 404),
        ("model", "session", 401),
        ("model", "error", 503),
        ("model", "error_revoked", 404),
    ],
)
def test_visual_wait_allows_ruling_and_checks_current_permissions(
    sqlite_mode: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    change: str | None,
    expected: int,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    original_evidence = case.get("formal-evidence", case.reader)
    original_logs = case.get("calibration-logs", case.reader)
    app = case.client.app
    assert isinstance(app, FastAPI)
    monkeypatch.setattr(app.state, "ocr_provider", OfflineOcr(None, None))
    entered, release = Event(), Event()

    def hold() -> None:
        entered.set()
        assert release.wait(20)

    if stage == "original":
        storage = app.state.storage_provider
        stored_object = storage.get

        def slow_get(namespace: str, workspace_id: str | int, key: str) -> bytes:
            hold()
            if change in ("source_error", "source_error_revoked"):
                raise OSError("合成对象存储暂不可用")
            return stored_object(namespace, workspace_id, key)

        monkeypatch.setattr(storage, "get", slow_get)
    elif stage == "raster":
        render = preview.render_page

        def slow_render(
            data: bytes,
            media_type: str,
            page_no: int,
            viewer: tuple[int, str, str | None] | None,
            *,
            max_edge: int | None = None,
        ) -> tuple[bytes, int, str]:
            hold()
            return render(data, media_type, page_no, viewer, max_edge=max_edge)

        monkeypatch.setattr(preview, "render_page", slow_render)

    def local_hints(raster: bytes, _config=None, *, authorize=None) -> list[dict[str, str]]:
        if authorize is not None:
            with authorize():
                pass
        assert raster.startswith(b"\x89PNG")
        if stage == "model":
            hold()
        if change in ("error", "error_revoked"):
            raise ValueError("合成模型暂不可用")
        return [{"text": HINT}]

    monkeypatch.setattr(app.state.model_gateway, "local_visual_hints", local_hints)
    page_no = 4 if stage == "raster" and change in ("source_error", "source_error_revoked") else 3
    with ThreadPoolExecutor(max_workers=2) as tasks:
        visual = tasks.submit(
            case.client.post,
            case.url("recognition/visual-review"),
            headers=case.reviewer.auth,
            json={"page_no": page_no, "engine": "LOCAL"},
        )
        try:
            assert entered.wait(10), f"{stage} 未进入等待"
            started = monotonic()
            ruling = tasks.submit(case.client.get, RULINGS, headers=case.admin).result(5)
            elapsed = monotonic() - started
            assert_status(ruling, 200)
            assert not visual.done()
            print(
                f"{sqlite_mode}/{stage}/{change}: 裁决 HTTP 200 用时 {elapsed:.3f}s，视觉仍在等待"
            )
            if change in ("read", "error_revoked"):
                updated = case.client.put(
                    case.url("acl"),
                    headers=case.admin,
                    json={
                        "scope_type": "USER",
                        "user_grants": [
                            user_access(case.reader),
                            user_access(case.reviewer, "DISCOVER"),
                        ],
                        "department_grants": [],
                    },
                )
                assert_status(updated, 204)
            elif change == "manage":
                revoke_manage(case)
            elif change in ("session", "source_error_revoked"):
                assert_status(
                    case.client.post(
                        "/api/v1/auth/change-password",
                        headers=case.reviewer.auth,
                        json={
                            "old_password": EMPLOYEE_PASSWORD,
                            "new_password": "Synthetic-Reviewer-Updated!2026",
                        },
                    ),
                    204,
                )
            assert not visual.done()
        finally:
            release.set()
        result = visual.result(10)

    assert_status(result, expected)
    if result.is_success:
        assert result.json()["suggestions"] == [{"text": HINT}]
    else:
        assert HINT not in result.text
    assert case.get("formal-evidence", case.reader) == original_evidence
    assert case.get("calibration-logs", case.reader) == original_logs


def test_sqlite_session_waiters_leave_threads_for_the_active_request() -> None:
    router = APIRouter()
    holder_ready, release_holder, peers_arrived = AsyncEvent(), AsyncEvent(), AsyncEvent()
    peer_count = 0

    async def enter_peer() -> None:
        nonlocal peer_count
        peer_count += 1
        if peer_count == 4:
            peers_arrived.set()

    def read(db: Database) -> int:
        return int(db.scalar(text("SELECT 1")) or 0)

    async def hold(value: Annotated[int, Depends(read)]) -> int:
        holder_ready.set()
        await release_holder.wait()
        return value

    # 同步路由模拟正常权限依赖取到连接后，业务处理还需要线程的请求。
    @router.get("/test-hold")
    def holder(value: Annotated[int, Depends(hold)]) -> int:
        return value

    @router.get("/test-read", dependencies=[Depends(enter_peer)])
    def peer(value: Annotated[int, Depends(read)]) -> int:
        return value

    app = create_app(module_routers=(router,))

    async def verify() -> None:
        limiter = current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 4
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://app"
            ) as client:
                first = create_task(client.get("/api/v1/test-hold"))
                await wait_for(holder_ready.wait(), timeout=4)
                peers = [create_task(client.get("/api/v1/test-read")) for _ in range(4)]
                await wait_for(peers_arrived.wait(), timeout=4)
                # 让已抵达的请求进入权限查询或等待数据库会话，再放开持有连接的请求。
                await sleep(0.15)
                release_holder.set()
                responses = await wait_for(gather(first, *peers), timeout=4)
                assert [response.json() for response in responses] == [1] * 5
        finally:
            release_holder.set()
            limiter.total_tokens = original_tokens

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(verify)
