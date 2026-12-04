"""视觉等待期间的裁决并发、权限复核及正式证据隔离。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    ReviewCase,
    published_library,  # noqa: F401 - 注册真实应用的合成资料夹具
    recognize,
    review_case,  # noqa: F401 - 注册复核人与已上传文件夹具
)
from test_knowledge_library_contract import user_access
from test_system_contract import EMPLOYEE_PASSWORD, assert_status

from app.modules.knowledge import preview
from app.modules.knowledge.recognition import OfflineOcr

RULINGS = "/api/v1/ontology/rulings"
SYSTEM = "/api/v1/system"
HINT = "这是一条仅供人工核对的合成提示"


@pytest.fixture(params=("file", "memory"), autouse=True)
def sqlite_mode(
    request: pytest.FixtureRequest,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    if request.param == "memory":
        monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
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


@pytest.mark.parametrize(
    ("stage", "change", "expected"),
    [
        ("original", None, 200),
        ("raster", None, 200),
        ("model", None, 200),
        ("model", "read", 404),
        ("model", "manage", 404),
        ("model", "session", 401),
        ("model", "error", 503),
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
            return stored_object(namespace, workspace_id, key)

        monkeypatch.setattr(storage, "get", slow_get)
    elif stage == "raster":
        render = preview.render_page

        def slow_render(
            data: bytes,
            media_type: str,
            page_no: int,
            viewer: tuple[int, str | None] | None,
            *,
            max_edge: int | None = None,
        ) -> tuple[bytes, int, str]:
            hold()
            return render(data, media_type, page_no, viewer, max_edge=max_edge)

        monkeypatch.setattr(preview, "render_page", slow_render)

    def local_hints(raster: bytes) -> list[dict[str, str]]:
        assert raster.startswith(b"\x89PNG")
        if stage == "model":
            hold()
        if change == "error":
            raise ValueError("合成模型暂不可用")
        return [{"text": HINT}]

    monkeypatch.setattr(app.state.model_gateway, "local_visual_hints", local_hints)
    with ThreadPoolExecutor(max_workers=2) as tasks:
        visual = tasks.submit(
            case.client.post,
            case.url("recognition/visual-review"),
            headers=case.reviewer.auth,
            json={"page_no": 3, "engine": "LOCAL"},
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
            if change == "read":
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
            elif change == "session":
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
