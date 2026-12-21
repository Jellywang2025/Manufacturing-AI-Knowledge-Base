"""通过正式资料上传验证 PostgreSQL 的鉴权、对象登记和补偿。"""

import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from threading import Event, get_ident

import jwt.api_jwt
import pytest
from fastapi import FastAPI
from httpx2 import Response
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from test_fde_checklist_contract import ATTACHMENTS, CHECKLISTS, ITEMS
from test_knowledge_library_contract import ORIGINAL, SPACES, LibraryUsers, library_users

from app.core.security import SessionTokens
from app.infra.minio_client import StorageProvider
from app.modules.fde_checklist.service import ARCHIVE_NAMESPACE
from app.modules.knowledge import service
from app.modules.knowledge.models import (
    Document,
    PendingUpload,
    Space,
    SpaceMember,
    UploadState,
    UserGrant,
)
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.models import AuditLog, RolePermission, User, UserRole, as_utc, utc_now
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import OpenClient, admin_token, assert_status, create_workspace

pytestmark = [
    pytest.mark.slow,
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独占持久卷 PostgreSQL 16"
    ),
]


@pytest.fixture
def users(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[LibraryUsers]:
    # 验证上传请求和对象补偿的连接。识别消费者在其他 V1 用例单独运行。
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "upload-txn", "资料事务验收厂")
        yield library_users((client, token, workspace["id"]))


def upload(
    users: LibraryUsers, name: str = "上传证据.pdf", *,
    alternate_actor: bool = False, own_grant: bool = False, authorization: dict[str, str] | None = None,
) -> Response:
    actor = users.secretary if alternate_actor else users.parent
    grantee = actor if own_grant else users.parent
    return users.client.post(
        f"{SPACES}/{users.space_id}/documents",
        headers=actor.auth if authorization is None else authorization,
        data={
            "metadata": json.dumps(
                {
                    "scope_type": "USER",
                    "version": "1",
                    "status": "ACTIVE",
                    "allow_download": False,
                    "user_grants": [{"user_id": grantee.id, "access": "READ"}],
                }
            )
        },
        files={"file": (name, ORIGINAL, "application/pdf")},
    )


def short_upload_session(
    app: FastAPI, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, str], Callable[[], None]]:
    user_id, version = app.state.session_tokens.verify(auth["Authorization"].split()[1])
    short = SessionTokens(app.state.settings.model_copy(update={"jwt_ttl_minutes": 1}))
    headers = {**auth, "Authorization": f"Bearer {short.issue(user_id, version)}"}

    class VerificationClock(datetime):
        instant = datetime.now(UTC)

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", VerificationClock)

    def expire() -> None:
        VerificationClock.instant += timedelta(seconds=61)

    return headers, expire


@contextmanager
def lock_catalog(users: LibraryUsers) -> Iterator[Session]:
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    with factory.begin() as db:
        assert db.connection().dialect.name == "postgresql"
        db.execute(text("SET LOCAL lock_timeout = '750ms'"))
        assert db.get(Space, users.space_id, with_for_update=True) is not None
        assert db.get(User, users.parent.id, with_for_update=True) is not None
        yield db


def assert_storage_outside_transactions(users: LibraryUsers) -> None:
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    with factory.begin() as db:
        assert db.connection().dialect.name == "postgresql"
        # 每项用例独占数据库。核查所有客户端连接，排除自动清理等 PG 内部进程。
        rows = db.execute(text("""
            SELECT activity.pid, activity.backend_type, activity.state,
                   activity.xact_start, locks.locktype
            FROM pg_stat_activity AS activity
            LEFT JOIN pg_locks AS locks ON locks.pid = activity.pid
            WHERE activity.datname = current_database() AND activity.pid <> pg_backend_pid()
                AND activity.backend_type = 'client backend'
                AND (activity.xact_start IS NOT NULL OR locks.locktype IS NOT NULL)
        """)).all()
        assert rows == []


def test_storage_probe_reports_the_client_holding_a_transaction(users: LibraryUsers) -> None:
    with lock_catalog(users) as db:
        pid = backend_pid(db)
        with pytest.raises(AssertionError, match=str(pid)):
            assert_storage_outside_transactions(users)
    assert_storage_outside_transactions(users)


def assert_catalog(users: LibraryUsers, *, documents: int, pending: int) -> None:
    with lock_catalog(users) as db:
        stored = db.scalars(select(Document)).all()
        jobs = db.scalars(select(RecognitionJob)).all()
        grants = db.scalars(select(UserGrant)).all()
        audits = db.scalars(
            select(AuditLog).where(AuditLog.action == "knowledge.document.upload")
        ).all()
        assert len(stored) == len(jobs) == len(grants) == len(audits) == documents
        assert len(db.scalars(select(PendingUpload)).all()) == pending
        assert all(
            row.diff is not None
            and row.diff["after"] == {
                "space_id": int(users.space_id), "scope_type": "USER", "allow_download": False,
            }
            for row in audits
        )


@pytest.mark.parametrize(("change", "status"), [("session", 401), ("membership", 404)])
def test_upload_holds_no_space_or_user_lock_during_storage_and_rechecks_permission(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch, change: str, status: int,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    put = storage.put
    started, release = Event(), Event()
    keys: list[str] = []

    def waiting_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        keys.append(key)
        started.set()
        assert release.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "put", waiting_put)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(upload, users)
        try:
            assert started.wait(15)
            assert_storage_outside_transactions(users)
            with lock_catalog(users) as db:
                (key,) = keys
                assert db.get(PendingUpload, key) is not None
                assert db.scalars(select(Document)).all() == []
                if change == "session":
                    db.execute(
                        update(User).where(User.id == users.parent.id)
                        .values(auth_version=User.auth_version + 1)
                    )
                else:
                    membership = db.get(SpaceMember, (users.space_id, users.parent.id))
                    assert membership is not None
                    db.delete(membership)
        finally:
            release.set()
        assert_status(writing.result(timeout=15), status)
    assert_catalog(users, documents=0, pending=0)
    with pytest.raises(FileNotFoundError):
        storage.get(NAMESPACE, users.workspace_id, keys[0])


def test_upload_rechecks_membership_after_reclaim_before_put(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    put, delete = storage.put, storage.delete
    stale = "pending-reclaim-fixture"
    with lock_catalog(users) as db:
        db.add(PendingUpload(
            space_id=users.space_id, object_key=stale,
            expires_at=utc_now() - timedelta(seconds=1),
        ))
    writes: list[str] = []

    def revoke_during_reclaim(namespace: str, workspace: str | int, key: str) -> None:
        assert_storage_outside_transactions(users)
        if key == stale:
            with lock_catalog(users) as db:
                membership = db.get(SpaceMember, (users.space_id, users.parent.id))
                assert membership is not None
                db.delete(membership)
        delete(namespace, workspace, key)

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str) -> str:
        writes.append(key)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "delete", revoke_during_reclaim)
    monkeypatch.setattr(storage, "put", observe_put)
    assert_status(upload(users), 404)
    assert writes == []
    # 已结束的旧预留可以回收，本次未写入的预留也已撤回。
    assert_catalog(users, documents=0, pending=0)


@pytest.mark.parametrize("operation", ["upload", "transfer"])
@pytest.mark.parametrize("point", ["valid", "before_put", "during_put"])
def test_document_operations_verify_jwt_across_storage_boundaries(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch, operation: str, point: str,
) -> None:
    api = users.client.app
    assert isinstance(api, FastAPI)
    storage: StorageProvider = api.state.storage_provider
    prior = "expiring-upload-older-reservation"
    endpoint = None
    if operation == "transfer":
        checklist = users.client.get(CHECKLISTS, headers=users.admin)
        assert_status(checklist, 200)
        item_id = checklist.json()["items"][0]["id"]
        source = users.client.post(
            f"{ITEMS}/{item_id}/attachments", headers=users.admin,
            files={"file": ("原件.pdf", ORIGINAL, "application/pdf")},
        )
        assert_status(source, 201)
        endpoint = f"{ATTACHMENTS}/{source.json()['id']}/transfer"
    elif point == "before_put":
        with lock_catalog(users) as db:
            db.add(PendingUpload(
                object_key=prior, space_id=users.space_id,
                expires_at=utc_now() - timedelta(seconds=1),
            ))

    headers, expire = short_upload_session(
        api, users.admin if operation == "transfer" else users.parent.auth, monkeypatch,
    )
    puts: list[str] = []
    put, get, delete_object = storage.put, storage.get, storage.delete

    def on_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str) -> str:
        assert_storage_outside_transactions(users)
        puts.append(key)
        stored = put(namespace, workspace, key, data, **kwargs)
        if point == "during_put":
            expire()
        return stored

    def on_get(namespace: str, workspace: str | int, key: str) -> bytes:
        content = get(namespace, workspace, key)
        if point == "before_put" and namespace == ARCHIVE_NAMESPACE:
            expire()
        return content

    def on_delete(namespace: str, workspace: str | int, key: str) -> None:
        delete_object(namespace, workspace, key)
        if point == "before_put" and key == prior:
            expire()

    monkeypatch.setattr(storage, "put", on_put)
    monkeypatch.setattr(storage, "get", on_get)
    monkeypatch.setattr(storage, "delete", on_delete)
    if operation == "upload":
        outcome = upload(users, authorization=headers)
    else:
        assert endpoint is not None
        outcome = users.client.post(endpoint, headers=headers, json={
            "space_id": users.space_id, "scope_type": "USER", "status": "ACTIVE", "version": "1",
            "allow_download": False,
            "user_grants": [{"user_id": users.parent.id, "access": "READ"}],
        })
    assert_status(outcome, 201 if point == "valid" else 401)
    assert len(puts) == (0 if point == "before_put" else 1)
    assert_catalog(users, documents=int(point == "valid"), pending=0)
    if point == "during_put":
        (key,) = puts
        with pytest.raises(FileNotFoundError):
            get(NAMESPACE, users.workspace_id, key)


def test_stale_cleanup_keeps_the_active_upload_and_retries_failed_deletion(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    put, delete = storage.put, storage.delete
    started, release = Event(), Event()
    keys, deleted = [], []

    def put_with_failure(
        namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str,
    ) -> str:
        keys.append(key)
        if len(keys) == 1:
            original = put(namespace, workspace, key, data, **kwargs)
            started.set()
            assert release.wait(15)
            return original
        original = put(namespace, workspace, key, data, **kwargs)
        if len(keys) == 2:
            raise OSError("受控写入响应丢失")
        return original

    def delete_with_failure(namespace: str, workspace: str | int, key: str) -> None:
        # 在真实回收 I/O 期间，独立连接仍能锁空间和使用者。
        assert_storage_outside_transactions(users)
        with lock_catalog(users):
            deleted.append(key)
        if len(deleted) == 1:
            raise OSError("受控的首次回收失败")
        delete(namespace, workspace, key)

    def age(key: str) -> None:
        with lock_catalog(users) as db:
            pending = db.get(PendingUpload, key)
            assert pending is not None
            pending.created_at = utc_now() - timedelta(minutes=11)
            if pending.state == UploadState.RECLAIMING:
                pending.expires_at = utc_now() - timedelta(seconds=1)

    monkeypatch.setattr(storage, "put", put_with_failure)
    monkeypatch.setattr(storage, "delete", delete_with_failure)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(upload, users, "在途.pdf")
        try:
            assert started.wait(15)
            assert_storage_outside_transactions(users)
            active = keys[0]
            age(active)
            assert_status(upload(users, "故障.pdf"), 503)
            _, failed = keys
            assert deleted == [failed]
            assert storage.get(NAMESPACE, users.workspace_id, active) == ORIGINAL
            assert storage.get(NAMESPACE, users.workspace_id, failed) == ORIGINAL
            assert_catalog(users, documents=0, pending=2)
        finally:
            release.set()
        assert_status(writing.result(timeout=15), 201)
    assert_catalog(users, documents=1, pending=1)
    age(failed)
    assert_status(upload(users, "重试回收.pdf"), 201)
    assert deleted == [failed, failed]
    # 客户端未收到对象写入结果时，保留待复核登记以覆盖迟到的服务端写入。
    assert_catalog(users, documents=2, pending=1)
    with pytest.raises(FileNotFoundError):
        storage.get(NAMESPACE, users.workspace_id, failed)
    assert storage.get(NAMESPACE, users.workspace_id, active) == ORIGINAL


def test_expired_writer_cannot_publish_and_late_object_is_reclaimed(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "UPLOAD_LEASE", timedelta(seconds=1))
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    put, delete = storage.put, storage.delete
    started, release = Event(), Event()
    keys: list[str] = []
    deleted: list[str] = []

    def late_put(
        namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str,
    ) -> str:
        keys.append(key)
        if len(keys) == 1:
            started.set()
            assert release.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    def observe_delete(namespace: str, workspace: str | int, key: str) -> None:
        assert_storage_outside_transactions(users)
        deleted.append(key)
        delete(namespace, workspace, key)

    monkeypatch.setattr(storage, "put", late_put)
    monkeypatch.setattr(storage, "delete", observe_delete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(upload, users, "迟到.pdf")
        try:
            assert started.wait(15)
            assert_storage_outside_transactions(users)
            (late,) = keys
            with lock_catalog(users) as db:
                pending = db.get(PendingUpload, late)
                assert pending is not None and pending.expires_at is not None
                remaining = (as_utc(pending.expires_at) - utc_now()).total_seconds()
            Event().wait(max(0, remaining) + 0.05)
            assert_status(upload(users, "新预留.pdf"), 201)
            with lock_catalog(users) as db:
                pending = db.get(PendingUpload, late)
                assert pending is not None and pending.state == UploadState.RECLAIMING
                assert pending.writer_settled is False
            assert deleted == [late]
        finally:
            release.set()
        assert_status(delayed.result(timeout=15), 409)
    assert deleted == [late, late]
    assert_catalog(users, documents=1, pending=0)
    with pytest.raises(FileNotFoundError):
        storage.get(NAMESPACE, users.workspace_id, late)


def test_late_writer_settlement_survives_competing_cleanup(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "UPLOAD_LEASE", timedelta(seconds=2))
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    put, delete, pending_for = storage.put, storage.delete, service._pending
    writer_waiting, release_writer = Event(), Event()
    cleanup_locked, release_cleanup = Event(), Event()
    keys: list[str] = []
    deletions: list[str] = []
    cleaner: list[int] = []
    cleaner_pids: list[int] = []

    def late_put(
        namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str,
    ) -> str:
        keys.append(key)
        if len(keys) == 1:
            writer_waiting.set()
            assert release_writer.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    def observe_delete(namespace: str, workspace: str | int, key: str) -> None:
        delete(namespace, workspace, key)
        deletions.append(key)
        if len(deletions) == 1:
            cleaner.append(get_ident())

    def pending_with_paused_cleanup(
        db: Session, space_id: int, key: str, *, skip_locked: bool = False,
    ) -> PendingUpload | None:
        pending = pending_for(db, space_id, key, skip_locked=skip_locked)
        if cleaner == [get_ident()] and key == keys[0] and not cleanup_locked.is_set():
            assert pending is not None and pending.state == UploadState.RECLAIMING
            cleaner_pids.append(backend_pid(db))
            cleanup_locked.set()
            assert release_cleanup.wait(15)
        return pending

    monkeypatch.setattr(storage, "put", late_put)
    monkeypatch.setattr(storage, "delete", observe_delete)
    monkeypatch.setattr(service, "_pending", pending_with_paused_cleanup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        late = pool.submit(upload, users, "失权迟到.pdf")
        try:
            assert writer_waiting.wait(15)
            (key,) = keys
            with factory.begin() as db:
                pending = db.get(PendingUpload, key)
                assert pending is not None and pending.expires_at is not None
                now = db.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(now, datetime)
                remaining = (pending.expires_at - now).total_seconds()
            Event().wait(max(0, remaining) + 0.05)
            running = pool.submit(upload, users, "触发清理.pdf", alternate_actor=True)
            assert cleanup_locked.wait(15)
            with factory.begin() as db:
                actor = db.get(User, users.parent.id, with_for_update=True)
                assert actor is not None
                actor.auth_version += 1
            release_writer.set()
            wait_for_blocked_session(factory, cleaner_pids[0])
        finally:
            release_writer.set()
            release_cleanup.set()
        assert_status(late.result(timeout=15), 401)
        assert_status(running.result(timeout=15), 201)
    assert deletions == [key, key]
    assert_catalog(users, documents=1, pending=0)
    with pytest.raises(FileNotFoundError):
        storage.get(NAMESPACE, users.workspace_id, key)


def test_final_upload_locks_grantee_and_actor_in_batch_revocation_order(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    put = storage.put
    waiting, release = Event(), Event()
    low, high = int(users.parent.id), int(users.secretary.id)
    assert low < high

    def waiting_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        waiting.set()
        assert release.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "put", waiting_put)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(upload, users, alternate_actor=True)
        try:
            assert waiting.wait(15)
            with factory.begin() as db:
                db.execute(text("SET LOCAL lock_timeout = '1s'"))
                grantee = db.get(User, low, with_for_update=True)
                assert grantee is not None
                release.set()
                wait_for_blocked_session(factory, backend_pid(db))
                actor = db.get(User, high, with_for_update=True)
                assert actor is not None
                actor.auth_version += 1
                grantee.auth_version += 1
        finally:
            release.set()
        assert_status(writing.result(timeout=15), 401)
    assert_catalog(users, documents=0, pending=0)


def test_upload_waiting_for_space_does_not_block_batch_revocation_of_actor(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    put = storage.put
    object_waiting, release_object = Event(), Event()
    space_locked, request_low_user = Event(), Event()
    members: list[int] = []
    low, high = int(users.parent.id), int(users.secretary.id)
    assert low < high

    def waiting_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        object_waiting.set()
        assert release_object.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    def membership_change() -> None:
        with factory.begin() as db:
            assert db.get(Space, users.space_id, with_for_update=True) is not None
            members.append(backend_pid(db))
            space_locked.set()
            assert request_low_user.wait(15)
            assert db.get(User, low, with_for_update={"read": True}) is not None

    monkeypatch.setattr(storage, "put", waiting_put)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(upload, users, alternate_actor=True, own_grant=True)
        try:
            assert object_waiting.wait(15)
            membership = pool.submit(membership_change)
            assert space_locked.wait(15)
            with factory.begin() as revoking:
                revoking.execute(text("SET LOCAL lock_timeout = '750ms'"))
                grantee = revoking.get(User, low, with_for_update=True)
                assert grantee is not None
                release_object.set()
                wait_for_blocked_session(factory, members[0])
                request_low_user.set()
                wait_for_blocked_session(factory, backend_pid(revoking))
                actor = revoking.get(User, high, with_for_update=True)
                assert actor is not None
                grantee.auth_version += 1
                actor.auth_version += 1
            membership.result(timeout=15)
        finally:
            release_object.set()
            request_low_user.set()
        assert_status(writing.result(timeout=15), 401)
    assert_catalog(users, documents=0, pending=0)


def test_upload_rechecks_operation_after_space_wait_before_locking_grant_target(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    put = storage.put
    object_waiting, release_object = Event(), Event()

    def wait_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        object_waiting.set()
        assert release_object.wait(15)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "put", wait_put)
    actor, grantee = int(users.secretary.id), int(users.parent.id)
    assert grantee < actor
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(upload, users, alternate_actor=True)
        try:
            assert object_waiting.wait(15)
            with factory.begin() as account_holder:
                assert account_holder.get(User, grantee, with_for_update=True) is not None
                with factory.begin() as space_holder:
                    assert space_holder.get(Space, users.space_id, with_for_update=True) is not None
                    release_object.set()
                    wait_for_blocked_session(factory, backend_pid(space_holder))
                    roles = select(UserRole.role_id).where(UserRole.user_id == actor)
                    space_holder.execute(delete(RolePermission).where(
                        RolePermission.role_id.in_(roles),
                        RolePermission.permission_code == "knowledge:upload",
                    ))
                    assert space_holder.get(SpaceMember, (users.space_id, actor)) is not None
                assert_status(writing.result(timeout=3), 404)
        finally:
            release_object.set()
    assert_catalog(users, documents=0, pending=0)


def test_formal_transfer_reads_writes_and_recovers_objects_outside_transactions(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    response = users.client.get(CHECKLISTS, headers=users.admin)
    assert_status(response, 200)
    item = response.json()["items"][0]["id"]
    attachment = users.client.post(
        f"{ITEMS}/{item}/attachments", headers=users.admin,
        files={"file": ("归档资料.pdf", ORIGINAL, "application/pdf")},
    )
    assert_status(attachment, 201)
    get, put, delete = storage.get, storage.put, storage.delete
    io: list[str] = []

    def observe_get(namespace: str, workspace: str | int, key: str) -> bytes:
        assert_storage_outside_transactions(users)
        io.append("get")
        return get(namespace, workspace, key)

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        assert_storage_outside_transactions(users)
        result = put(namespace, workspace, key, data, **kwargs)
        io.append("put")
        if io == ["get", "put"]:
            raise OSError("首次转存的写入响应丢失")
        return result

    def observe_delete(namespace: str, workspace: str | int, key: str) -> None:
        assert_storage_outside_transactions(users)
        io.append("delete")
        delete(namespace, workspace, key)

    monkeypatch.setattr(storage, "get", observe_get)
    monkeypatch.setattr(storage, "put", observe_put)
    monkeypatch.setattr(storage, "delete", observe_delete)
    endpoint = f"{ATTACHMENTS}/{attachment.json()['id']}/transfer"
    form = {
        "space_id": users.space_id, "scope_type": "USER", "status": "ACTIVE",
        "version": "1", "allow_download": False,
        "user_grants": [{"user_id": users.parent.id, "access": "READ"}],
    }
    assert_status(users.client.post(endpoint, headers=users.admin, json=form), 503)
    assert_catalog(users, documents=0, pending=1)
    completed = users.client.post(endpoint, headers=users.admin, json=form)
    assert_status(completed, 201)
    replay = users.client.post(endpoint, headers=users.admin, json=form)
    assert_status(replay, 201)
    assert replay.json() == completed.json()
    assert io == ["get", "put", "delete", "get", "put"]
    assert_catalog(users, documents=1, pending=1)


def test_formal_transfer_rechecks_web_session_after_source_read_before_put(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    checklist = users.client.get(CHECKLISTS, headers=users.admin)
    assert_status(checklist, 200)
    item = checklist.json()["items"][0]["id"]
    source = users.client.post(
        f"{ITEMS}/{item}/attachments", headers=users.admin,
        files={"file": ("源凭证.pdf", ORIGINAL, "application/pdf")},
    )
    assert_status(source, 201)
    get, put = storage.get, storage.put
    writes: list[str] = []

    def revoke_on_read(namespace: str, workspace: str | int, key: str) -> bytes:
        content = get(namespace, workspace, key)
        assert_storage_outside_transactions(users)
        with lock_catalog(users) as db:
            admin = db.scalar(select(User).where(User.is_fde_admin.is_(True)).with_for_update())
            assert admin is not None
            admin.auth_version += 1
        return content

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str) -> str:
        writes.append(key)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "get", revoke_on_read)
    monkeypatch.setattr(storage, "put", observe_put)
    response = users.client.post(
        f"{ATTACHMENTS}/{source.json()['id']}/transfer", headers=users.admin,
        json={
            "space_id": users.space_id, "scope_type": "USER", "status": "ACTIVE",
            "version": "1", "allow_download": False,
            "user_grants": [{"user_id": users.parent.id, "access": "READ"}],
        },
    )
    assert_status(response, 401)
    assert writes == []
    assert_catalog(users, documents=0, pending=0)


@pytest.mark.parametrize("committed", [False, True])
def test_database_failure_discards_uncommitted_upload_and_preserves_committed_object(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch, committed: bool,
) -> None:
    storage: StorageProvider = users.client.app.state.storage_provider  # type: ignore[union-attr]
    commit = Session.commit
    filename = "提交回执异常.pdf"
    keys: list[str] = []

    def fail_commit(db: Session) -> None:
        key = db.scalar(select(Document.object_key).where(Document.filename == filename))
        if key is None:
            commit(db)
            return
        keys.append(key)
        if committed:
            commit(db)
        raise OperationalError("受控的数据库提交响应异常", None, OSError())

    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(OperationalError, match="提交响应异常"):
        upload(users, filename)
    (key,) = keys
    assert_catalog(users, documents=int(committed), pending=0)
    if committed:
        assert storage.get(NAMESPACE, users.workspace_id, key) == ORIGINAL
    else:
        with pytest.raises(FileNotFoundError):
            storage.get(NAMESPACE, users.workspace_id, key)
