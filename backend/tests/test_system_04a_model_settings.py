"""工作空间配置通过真实问答、视觉复核和候选连通测试消费。"""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Event, Thread
from typing import cast
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from knowledge_qa_support import ask, recognized, upload_original
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from test_knowledge_library_contract import (
    LIBRARY_PERMISSIONS,
    ORIGINAL,
    Member,
    create_space,
    document_url,
    user_access,
)

from app.modules.knowledge import preview, recognition_queue, review_router
from app.modules.knowledge.models import Document
from app.modules.knowledge.qa_models import Embedding
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage, SourceLine
from tests.test_analytics_overview_contract import account
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    MODEL_SETTINGS,
    USERS,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)


@pytest.fixture
def loopback_headers() -> tuple[Event, list[str]]:
    return Event(), []


@pytest.fixture
def loopback_model(loopback_headers: tuple[Event, list[str]]) -> Iterator[
    tuple[str, list[tuple[str, str, str]]]
]:
    calls: list[tuple[str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            seen, paths = loopback_headers
            paths.append(self.path)
            seen.set()
            return True

        def reply(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            calls.append((self.path, "", self.headers.get("Authorization", "")))
            self.reply(200 if not self.path.startswith("/unavailable/") else 503, {"data": []})

        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            content = self.rfile.read(length)
            if len(content) != length:
                return
            payload = json.loads(content)
            model = payload["model"]
            calls.append((self.path, model, self.headers.get("Authorization", "")))
            if self.path.endswith("/embeddings"):
                self.reply(
                    200,
                    {
                        "data": [
                            {"index": i, "embedding": [1.0, 0.0, *([0.0] * 1534)]}
                            for i, _ in enumerate(payload["input"])
                        ]
                    },
                )
            elif self.path.endswith("/chat/completions"):
                message = (
                    "单据识别提示：HN-2407" if "/vision/" in self.path else "交接单编号是 HN-2407。"
                )
                self.reply(200, {"choices": [{"message": {"content": message}}]})
            else:
                self.reply(404, {})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_candidate_test_and_per_workspace_model_consumption(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    loopback_model: tuple[str, list[tuple[str, str, str]]],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("三模型业务消费包含 PostgreSQL 向量检索，通过专用插件验证")
    base, calls = loopback_model
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", f"{base}/environment/v1")
    synthetic_keys: list[str] = []
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        for name in ("left", "right"):
            workspace = create_workspace(client, admin, name, f"{name} 工厂")["id"]
            auth = headers(admin, workspace)
            for kind in ("chat", "vision", "embedding"):
                model_name = f"{name}-{kind}"
                key = token_urlsafe(26)
                synthetic_keys.append(key)
                candidate = {
                    "base_url": f"{base}/{name}/{kind}/v1",
                    "model_name": model_name,
                    "api_key": key,
                }
                previous = client.get(MODEL_SETTINGS, headers=auth, params={"kind": kind}).json()
                success = client.post(
                    f"{MODEL_SETTINGS}/test", headers=auth, params={"kind": kind}, json=candidate
                )
                assert_status(success, 200)
                assert success.json() == {"success": True}
                assert (f"/{name}/{kind}/v1/models", "", f"Bearer {key}") in calls
                assert (
                    client.get(MODEL_SETTINGS, headers=auth, params={"kind": kind}).json()
                    == previous
                )
                assert_status(
                    client.put(MODEL_SETTINGS, headers=auth, params={"kind": kind}, json=candidate),
                    204,
                )
                saved = client.get(MODEL_SETTINGS, headers=auth, params={"kind": kind}).json()
                assert saved["model_name"] == model_name and saved["source"] == "workspace"
                assert saved["api_key_masked"] == f"****{key[-4:]}"
                rejected = client.put(
                    MODEL_SETTINGS,
                    headers=auth,
                    params={"kind": kind},
                    json={
                        "base_url": f"{base}/unavailable/{kind}/v1",
                        "model_name": model_name,
                    },
                )
                assert_status(rejected, 422)
                failed = client.post(
                    f"{MODEL_SETTINGS}/test",
                    headers=auth,
                    params={"kind": kind},
                    json={
                        **candidate,
                        "base_url": f"{base}/unavailable/{kind}/v1",
                        "api_key": "",
                    },
                )
                assert failed.json() == {"success": False}
                assert (
                    client.get(MODEL_SETTINGS, headers=auth, params={"kind": kind}).json() == saved
                )
            department = create_department(client, auth, "验收部门")["id"]
            role = create_role(
                client, auth, role_payload("SELF_ONLY", permissions=LIBRARY_PERMISSIONS)
            )["id"]
            reader = account(client, auth, f"{name}-reader", department, [role])
            viewer = Member(reader.id, reader.username, reader.auth)
            fde = Member(
                client.get(f"{API}/auth/me", headers=auth).json()["user_id"], "治理账号", auth
            )
            space = create_space(client, auth, "资料验收", [viewer])
            document = upload_original(
                client,
                auth,
                space,
                "合成交接资料.pdf",
                ORIGINAL,
                scope_type="USER",
                allow_download=True,
                user_grants=[user_access(viewer), user_access(fde)],
            )
            recognized(client, reader.auth, document)
            response = ask(client, reader.auth, space, "交接单编号是什么？")
            assert response["citations"] and "HN-2407" in response["answer"]
            visual = client.post(
                document_url(document, "recognition/visual-review"),
                headers=auth,
                json={"page_no": 1, "engine": "LOCAL"},
            )
            assert_status(visual, 200)
            assert "HN-2407" in visual.json()["suggestions"][0]["text"]
            acl_update = client.put(
                document_url(document, "acl"),
                headers=auth,
                json={
                    "scope_type": "USER",
                    "allow_download": True,
                    "user_grants": [user_access(viewer, "DISCOVER"), user_access(fde)],
                },
            )
            assert_status(acl_update, 204)
            (acl,) = client.get(
                AUDIT_LOGS, headers=auth, params={"action": "knowledge.document.acl"}
            ).json()
            change = acl["diff"]
            assert user_access(viewer) in change["before"]["user_grants"]
            assert user_access(viewer, "DISCOVER") in change["after"]["user_grants"]
            assert "revision" not in change["after"] and "filename" not in change["after"]
            assert_status(
                client.get(document_url(document, "preview"), headers=reader.auth), 403, 404
            )
            for kind, path, key in zip(
                ("chat", "vision", "embedding"),
                ("chat/completions", "chat/completions", "embeddings"),
                synthetic_keys[-3:],
                strict=True,
            ):
                assert (f"/{name}/{kind}/v1/{path}", f"{name}-{kind}", f"Bearer {key}") in calls
            audit = client.get(AUDIT_LOGS, headers=auth)
            assert all(key not in audit.text for key in synthetic_keys)
            assert_status(client.get(f"{API}/auth/me", headers=reader.auth), 200)


@pytest.mark.parametrize("stage", ["render", "queue"])
@pytest.mark.parametrize("change", ["config", "logout"])
def test_ac01_visual_change_before_the_sending_thread_prevents_outbound_request(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    loopback_model: tuple[str, list[tuple[str, str, str]]],
    stage: str,
    change: str,
) -> None:
    base, traffic = loopback_model
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", f"{base}/fixture/v1")
    with open_client() as client:
        login = admin_token(client, isolated_env)
        workspace = create_workspace(client, login, "visual-revision", "视觉配置更新")["id"]
        admin = headers(login, workspace)
        actor = Member(
            client.get(f"{API}/auth/me", headers=admin).json()["user_id"], "治理操作者", admin
        )
        space = create_space(client, admin, "渲染后重检", [])
        document = upload_original(
            client,
            admin,
            space,
            "授权验证.pdf",
            ORIGINAL,
            scope_type="USER",
            user_grants=[user_access(actor)],
        )

        def vision(name: str) -> None:
            assert_status(
                client.put(
                    MODEL_SETTINGS,
                    headers=admin,
                    params={"kind": "vision"},
                    json={
                        "base_url": f"{base}/{name}/vision/v1",
                        "model_name": name,
                        "api_key": token_urlsafe(23),
                    },
                ),
                204,
            )

        vision("old")
        rendered, proceed = Event(), Event()
        render = preview.render_page
        dispatch = review_router.to_thread

        def stop_before_outbound(*args, **kwargs):
            raster = render(*args, **kwargs)
            rendered.set()
            assert proceed.wait(8)
            return raster

        async def stop_in_queue(function, *args, **kwargs):
            if function is review_router.visual_hints:
                rendered.set()
                assert await dispatch(proceed.wait, 8)
            return await dispatch(function, *args, **kwargs)

        if stage == "render":
            monkeypatch.setattr(preview, "render_page", stop_before_outbound)
        else:
            monkeypatch.setattr(review_router, "to_thread", stop_in_queue)
        with ThreadPoolExecutor(max_workers=1) as requests:
            result = requests.submit(
                client.post,
                document_url(document, "recognition/visual-review"),
                headers=admin,
                json={"page_no": 1, "engine": "LOCAL"},
            )
            try:
                assert rendered.wait(6)
                if change == "config":
                    vision("new")
                else:
                    assert_status(client.post(f"{API}/auth/logout", headers=admin), 204)
            finally:
                proceed.set()
            assert_status(result.result(timeout=6), 409 if change == "config" else 401)
        assert not any("/vision/" in path for path, _, _ in traffic)


@pytest.mark.parametrize("stage", ["vision-headers", "vision-body", "probe-headers"])
def test_ac01_model_rotation_at_wire_boundary_rejects_stale_headers_or_image(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    loopback_model: tuple[str, list[tuple[str, str, str]]],
    loopback_headers: tuple[Event, list[str]],
    stage: str,
) -> None:
    base, traffic = loopback_model
    seen, paths = loopback_headers
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    with open_client() as client:
        login = admin_token(client, isolated_env)
        workspace = create_workspace(client, login, "outbound-boundary", "外发校验")["id"]
        admin = headers(login, workspace)
        probe = stage == "probe-headers"
        kind = "chat" if probe else "vision"

        def save(name: str) -> None:
            assert_status(client.put(MODEL_SETTINGS, headers=admin, params={"kind": kind}, json={
                "base_url": f"{base}/{name}/{kind}/v1", "model_name": name,
                "api_key": token_urlsafe(18),
            }), 204)

        save("old")
        if probe:
            path = f"{MODEL_SETTINGS}/test"
            payload = None
        else:
            actor = Member(client.get(f"{API}/auth/me", headers=admin).json()["user_id"], "治理人员", admin)
            space = create_space(client, admin, "外发资料", [])
            doc = upload_original(client, admin, space, "合成附件.pdf", ORIGINAL,
                                  scope_type="USER", user_grants=[user_access(actor)])
            path = document_url(doc, "recognition/visual-review")
            payload = {"page_no": 1, "engine": "LOCAL"}
        stream = httpx.Client.stream
        changed = Event()
        boundary = (
            "http11.send_request_headers.complete" if stage == "vision-body"
            else "connection.connect_tcp.complete"
        )

        @contextmanager
        def intercept(transport, method, url, **kwargs):
            assert str(url).startswith(f"{base}/old/")
            extensions = kwargs.get("extensions", {})
            check = extensions.get("trace")

            def trace(event, info):
                if event == boundary and not changed.is_set():
                    if stage == "vision-body":
                        assert seen.wait(4)
                    save("new")
                    changed.set()
                if check is not None:
                    check(event, info)

            kwargs["extensions"] = {**extensions, "trace": trace}
            with stream(transport, method, url, **kwargs) as response:
                yield response

        monkeypatch.setattr(httpx.Client, "stream", intercept)
        assert_status(client.post(path, headers=admin, json=payload), 409)
        received_paths = [request_path for request_path, _, _ in traffic]
        assert changed.is_set() and not received_paths
        assert bool(paths) == (stage == "vision-body")


@pytest.mark.parametrize("revoke", [False, True], ids=["online", "last-reader-revoked"])
def test_ac01_legacy_preindex_rechecks_the_only_reader_before_sending_body(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    loopback_model: tuple[str, list[tuple[str, str, str]]],
    loopback_headers: tuple[Event, list[str]],
    revoke: bool,
) -> None:
    base, traffic = loopback_model
    seen, headers_received = loopback_headers
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", f"{base}/index/v1")
    with open_client() as client:
        login = admin_token(client, isolated_env)
        workspace = create_workspace(client, login, "preindex-guard", "向量授权验证")["id"]
        admin = headers(login, workspace)
        department = create_department(client, admin, "资料部门")["id"]
        role = create_role(client, admin, role_payload("SELF_ONLY", permissions=["knowledge:read"]))["id"]
        reader = account(client, admin, "preindex_reader", department, [role])
        member = Member(reader.id, reader.username, reader.auth)
        space = create_space(client, admin, "预索引验证", [member])
        creator = client.get(f"{API}/auth/me", headers=admin).json()["user_id"]
        page = RecognitionPage(page_no=1, source="ELECTRONIC", lines=[SourceLine(
            page_no=1, text="已识别的合成测试原文", bbox=(0.1, 0.1, 0.5, 0.2), confidence=1.0,
        )])
        app = cast(FastAPI, client.app)
        factory = app.state.session_factory
        with factory.begin() as db:
            # 从识别已落库的状态验证真实预索引入口，避免后台识别与断点竞争。
            document = Document(space_id=space, filename="synthetic.pdf", object_key=uuid4().hex,
                                media_type="application/pdf", uploaded_by=creator, version="签署版",
                                status="ACTIVE", scope_type="COMPANY", allow_download=True)
            db.add(document)
            db.flush()
            db.add(RecognitionJob(document_id=document.id, status="READY", pages=[page.model_dump(mode="json")]))

        stream = httpx.Client.stream
        disabled = Event()

        @contextmanager
        def intercept(transport, method, url, **kwargs):
            assert str(url) == f"{base}/index/v1/embeddings"
            extensions = kwargs["extensions"]
            check = extensions["trace"]

            def trace(event, info):
                check(event, info)
                if revoke and event == "http11.send_request_headers.complete":
                    assert seen.wait(4)
                    assert_status(client.post(f"{USERS}/{reader.id}/disable", headers=admin), 204)
                    disabled.set()

            kwargs["extensions"] = {**extensions, "trace": trace}
            with stream(transport, method, url, **kwargs) as response:
                yield response

        monkeypatch.setattr(httpx.Client, "stream", intercept)
        recognition_queue.index_recognized_pages(app, factory, document, workspace, [page])
        assert seen.is_set() and bool(headers_received)
        assert disabled.is_set() == revoke
        sent_paths = [request_path for request_path, _, _ in traffic]
        assert bool(sent_paths) != revoke
        with factory() as db:
            assert db.scalar(select(func.count(Embedding.digest)).where(
                Embedding.document_id == document.id,
            )) == int(not revoke)
