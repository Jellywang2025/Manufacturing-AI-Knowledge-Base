"""通过正式资料上传验证 PostgreSQL 的鉴权、对象登记和补偿。"""

import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event

import pytest
from httpx import Response
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from test_knowledge_library_contract import ORIGINAL, SPACES, LibraryUsers, library_users

from app.infra.minio_client import StorageProvider
from app.modules.knowledge.models import Document, PendingUpload, Space, SpaceMember, UserGrant
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.models import AuditLog, User, utc_now
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import OpenClient, admin_token, assert_status, create_workspace

pytestmark = [
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独占持久卷 PostgreSQL 16"
    ),
]


@pytest.fixture
def users(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[LibraryUsers]:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "upload-txn", "资料事务验收厂")
        yield library_users((client, token, workspace["id"]))


def upload(users: LibraryUsers, name: str = "上传证据.pdf") -> Response:
    return users.client.post(
        f"{SPACES}/{users.space_id}/documents",
        headers=users.parent.auth,
        data={
            "metadata": json.dumps(
                {
                    "scope_type": "USER",
                    "version": "1",
                    "status": "ACTIVE",
                    "allow_download": False,
                    "user_grants": [{"user_id": users.parent.id, "access": "READ"}],
                }
            )
        },
        files={"file": (name, ORIGINAL, "application/pdf")},
    )


@contextmanager
def lock_catalog(users: LibraryUsers) -> Iterator[Session]:
    factory: sessionmaker[Session] = users.client.app.state.session_factory  # type: ignore[union-attr]
    with factory.begin() as db:
        assert db.connection().dialect.name == "postgresql"
        db.execute(text("SET LOCAL lock_timeout = '750ms'"))
        assert db.get(Space, users.space_id, with_for_update=True) is not None
        assert db.get(User, users.parent.id, with_for_update=True) is not None
        yield db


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

    monkeypatch.setattr(storage, "put", put_with_failure)
    monkeypatch.setattr(storage, "delete", delete_with_failure)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(upload, users, "在途.pdf")
        try:
            assert started.wait(15)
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
    assert_catalog(users, documents=2, pending=0)
    with pytest.raises(FileNotFoundError):
        storage.get(NAMESPACE, users.workspace_id, failed)
    assert storage.get(NAMESPACE, users.workspace_id, active) == ORIGINAL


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
