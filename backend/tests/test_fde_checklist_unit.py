from collections.abc import Iterator
from contextlib import contextmanager
from os import environ
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from test_fde_checklist_contract import (
    ARCHIVE,
    ATTACHMENTS,
    CHECKLISTS,
    CONTENT_TYPE,
    EVIDENCE,
    FILENAME,
    ITEMS,
    NOTES,
    create_item,
    create_note,
    factory_auth,
    get_json,
    item_payload,
    upload_attachment,
)
from test_system_contract import (
    API,
    CHANGED_PASSWORD,
    OpenClient,
    admin_token,
    assert_status,
    bootstrap_login,
    change_bootstrap_password,
    headers,
    login,
)

from app.core.config import Settings
from app.infra.minio_client import LocalFsStorageProvider
from app.main import create_app
from app.modules.fde_checklist.models import ArchiveAttachment
from app.modules.system.models import AuditLog
from tests.sqlite_case_template import (
    PreparedAdminClient,
    SqliteCaseRestore,
    SqliteCaseTemplates,
    prepared_sqlite_case,
)


def freeze_checklist_admin(_client: TestClient) -> None:
    # 只复制管理员引导后的数据库，正式登录在每例自己的应用上执行。
    return None


@pytest.fixture
def checklist_admin_client(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> PreparedAdminClient:
    # 保留自定义应用配置下的原始引导路径。
    custom_settings = Path(".env").exists() or any(
        name.casefold() in Settings.model_fields and value != isolated_env.get(name.upper())
        for name, value in environ.items()
    )
    username = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]

    def prepare(client: TestClient) -> TestClient:
        initial = bootstrap_login(client, isolated_env)
        change_bootstrap_password(client, isolated_env, initial["access_token"])
        return client

    @contextmanager
    def start_authenticated() -> Iterator[tuple[TestClient, str]]:
        if custom_settings:
            with open_client() as client:
                yield client, admin_token(client, isolated_env)
            return
        with prepared_sqlite_case(
            request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
            username, prepare, freeze_checklist_admin, lambda client, _: client,
        ) as client:
            session = login(client, username, CHANGED_PASSWORD)
            yield client, session["access_token"]

    return start_authenticated


def test_completion_retries_keep_the_original_completion_record(
    checklist_admin_client: PreparedAdminClient, isolated_env: dict[str, str]
) -> None:
    with checklist_admin_client() as (client, token):
        auth = factory_auth(client, token)
        item = get_json(client, auth, CHECKLISTS)["items"][0]
        path = f"{ITEMS}/{item['id']}"
        complete = {"status": "COMPLETED"}
        first = client.patch(path, headers=auth, json=complete)
        assert_status(first, 200)
        completed = first.json()
        retried = client.patch(path, headers=auth, json=complete)
        assert_status(retried, 200)
        assert (
            completed["completed_at"]
            and retried.json()["completed_at"] == completed["completed_at"]
        )
        assert completed["completed_by_name"] == isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]

        skipped = client.patch(path, headers=auth, json={"status": "SKIPPED"})
        assert_status(skipped, 200)
        assert skipped.json()["completed_at"] is None
        assert skipped.json()["completed_by"] is None


def test_writes_and_download_are_audited_in_the_selected_workspace(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        assert_status(client.get(CHECKLISTS, headers=headers(token)), 400)
        auth = factory_auth(client, token)
        stage = get_json(client, auth, CHECKLISTS)["items"][0]["stage_code"]
        item = create_item(client, auth, item_payload(stage))
        item_id = item["id"]
        note_id = create_note(client, auth, item_id)["id"]
        attachment_id = upload_attachment(client, auth, item_id)["id"]
        assert_status(
            client.patch(f"{ITEMS}/{item_id}", headers=auth, json={"status": "COMPLETED"}), 200
        )
        assert_status(
            client.patch(f"{NOTES}/{note_id}", headers=auth, json={"content": "已复核"}), 200
        )
        assert_status(client.get(f"{ATTACHMENTS}/{attachment_id}/download", headers=auth), 200)
        assert_status(client.delete(f"{NOTES}/{note_id}", headers=auth), 204)
        assert_status(client.delete(f"{ITEMS}/{item_id}", headers=auth), 204)
        assert get_json(client, auth, ARCHIVE) == {"notes": [], "attachments": []}

        actor_id = get_json(client, auth, f"{API}/auth/me")["user_id"]
        logs = get_json(client, auth, f"{API}/system/audit-logs")
        events = {(row["action"], row["resource_id"], row["user_id"]) for row in logs}
        expected = {
            "fde.item.create": item_id,
            "fde.item.update": item_id,
            "fde.item.delete": item_id,
            "fde.note.create": note_id,
            "fde.note.update": note_id,
            "fde.note.delete": note_id,
            "fde.attachment.upload": attachment_id,
            "fde.attachment.download": attachment_id,
            "fde.attachment.delete": attachment_id,
        }
        assert {(action, resource, actor_id) for action, resource in expected.items()} <= events


def test_a_failed_checklist_delete_keeps_a_retryable_archive_without_downloads(
    checklist_admin_client: PreparedAdminClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with checklist_admin_client() as (client, token):
        auth = factory_auth(client, token)
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        note_id = create_note(client, auth, item_id)["id"]
        first = upload_attachment(client, auth, item_id)
        second = upload_attachment(client, auth, item_id)
        storage_root = Path(isolated_env["STORAGE_LOCAL_ROOT"])
        first_path = storage_root / first["storage_key"]
        second_path = storage_root / second["storage_key"]

        app = cast(FastAPI, client.app)
        provider: LocalFsStorageProvider = app.state.storage_provider
        delete = provider.delete

        def fail_one_object(namespace: str, workspace_id: int, relative_key: str) -> None:
            if first["storage_key"].endswith(f"/{relative_key}"):
                raise OSError("本机测试模拟对象存储暂不可用")
            delete(namespace, workspace_id, relative_key)

        item_path = f"{ITEMS}/{item_id}"
        with monkeypatch.context() as interrupted:
            interrupted.setattr(provider, "delete", fail_one_object)
            assert_status(client.delete(item_path, headers=auth), 503)
            assert get_json(client, auth, item_path)["deletion_pending"] is True
            archive = get_json(client, auth, ARCHIVE)
            assert [note["id"] for note in archive["notes"]] == [note_id]
            assert all(record["deletion_pending"] for record in archive["attachments"])
            assert first_path.exists() and not second_path.exists()
            for attachment in (first, second):
                target = f"{ATTACHMENTS}/{attachment['id']}/download"
                assert_status(client.get(target, headers=auth), 404)

        assert_status(client.delete(item_path, headers=auth), 204)
        assert get_json(client, auth, ARCHIVE) == {"notes": [], "attachments": []}
        assert not first_path.exists() and not second_path.exists()


def test_upload_encodes_the_display_name_and_uses_an_opaque_object_key(
    checklist_admin_client: PreparedAdminClient,
) -> None:
    with checklist_admin_client() as (client, token):
        auth = factory_auth(client, token)
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        upload_path = f"{ITEMS}/{item_id}/attachments"
        response = client.post(
            upload_path, headers=auth, files={"file": ("../访谈纪要.txt", b"abc", "text/plain")}
        )
        assert_status(response, 201)
        attachment = response.json()
        assert attachment["filename"] == "访谈纪要.txt"
        assert "访谈" not in attachment["storage_key"]
        download = client.get(f"{ATTACHMENTS}/{attachment['id']}/download", headers=auth)
        assert_status(download, 200)
        assert download.headers["content-disposition"] == (
            "attachment; filename*=UTF-8''%E8%AE%BF%E8%B0%88%E7%BA%AA%E8%A6%81.txt"
        )
        assert download.headers["cache-control"] == "private, no-store"
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-type"] == "application/octet-stream"
        assert download.content == b"abc"


def test_checklist_rejects_text_that_postgresql_cannot_store(
    checklist_admin_client: PreparedAdminClient,
) -> None:
    with checklist_admin_client() as (client, token):
        auth = factory_auth(client, token)
        item = get_json(client, auth, CHECKLISTS)["items"][0]
        item_path = f"{ITEMS}/{item['id']}"
        assert_status(
            client.post(
                ITEMS, headers=auth, json=item_payload(item["stage_code"], title="含\x00空字符")
            ),
            422,
        )
        assert_status(client.patch(item_path, headers=auth, json={"guide": "含\x00空字符"}), 422)
        assert_status(
            client.post(f"{item_path}/notes", headers=auth, json={"content": "含\x00空字符"}), 422
        )
        assert get_json(client, auth, item_path) == item


def test_failed_upload_receipt_leaves_no_attachment_object_or_metadata(
    checklist_admin_client: PreparedAdminClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with checklist_admin_client() as (client, token):
        auth = factory_auth(client, token)
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        provider: LocalFsStorageProvider = cast(FastAPI, client.app).state.storage_provider
        put = provider.put

        def fail_after_write(
            namespace: str, workspace_id: int, relative_key: str, data: bytes, *, content_type: str
        ) -> str:
            put(namespace, workspace_id, relative_key, data, content_type=content_type)
            raise OSError("本机测试模拟收到存储错误回执")

        monkeypatch.setattr(provider, "put", fail_after_write)
        response = client.post(
            f"{ITEMS}/{item_id}/attachments",
            headers=auth,
            files={"file": (FILENAME, EVIDENCE, CONTENT_TYPE)},
        )
        assert_status(response, 503)
        archive = get_json(client, auth, ARCHIVE)
        assert archive["attachments"] == []
        assert not any(
            path.is_file() for path in Path(isolated_env["STORAGE_LOCAL_ROOT"]).rglob("*")
        )


@pytest.mark.parametrize("outcome", ["committed", "rolled_back", "undetermined"])
def test_upload_compensation_preserves_referenced_objects_when_commit_ack_is_lost(
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        engine: Engine = app.state.session_factory.kw["bind"]
        commit = Session.commit
        fault_delivered = False

        def missing_ack(db: Session) -> None:
            nonlocal fault_delivered
            upload = any(
                isinstance(row, AuditLog) and row.action == "fde.attachment.upload"
                for row in db.new
            )
            if not upload:
                commit(db)
                return
            fault_delivered = True
            if outcome == "committed":
                commit(db)
            else:
                db.flush()
            raise SQLAlchemyError("测试注入：提交回执不可用")

        def stop_probe(_conn, _cursor, statement, _params, _ctx, _many) -> None:
            if (
                outcome == "undetermined"
                and fault_delivered
                and ("SELECT fde_archive_attachment.id" in statement and "object_id" in statement)
            ):
                raise SQLAlchemyError("测试注入：提交状态无法查询")

        with monkeypatch.context() as fault:
            fault.setattr(Session, "commit", missing_ack)
            event.listen(engine, "before_cursor_execute", stop_probe)
            try:
                response = client.post(
                    f"{ITEMS}/{item_id}/attachments",
                    headers=auth,
                    files={"file": (FILENAME, EVIDENCE, CONTENT_TYPE)},
                )
                assert_status(response, 500)
                assert fault_delivered
            finally:
                event.remove(engine, "before_cursor_execute", stop_probe)

        # 在独立事务确认实际持久化状态，避免沿用异常请求中的 ORM 缓存。
        with Session(engine) as db:
            rows = db.scalars(select(ArchiveAttachment)).all()
            receipts = db.scalars(
                select(AuditLog).where(AuditLog.action == "fde.attachment.upload")
            ).all()
            assert len(rows) == len(receipts) == (1 if outcome == "committed" else 0)
        files = [
            path for path in Path(isolated_env["STORAGE_LOCAL_ROOT"]).rglob("*") if path.is_file()
        ]
        assert len(files) == (0 if outcome == "rolled_back" else 1)
        if outcome == "committed":
            downloaded = client.get(f"{ATTACHMENTS}/{rows[0].id}/download", headers=auth)
            assert_status(downloaded, 200)
            assert downloaded.content == EVIDENCE
