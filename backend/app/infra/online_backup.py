"""PostgreSQL 一致性快照与对象归档，供统一队列和运维命令调用。"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from uuid import uuid4

import psycopg
from minio import Minio
from minio.datatypes import Object
from minio.error import S3Error
from psycopg.conninfo import make_conninfo
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.infra import backup_database
from app.infra.minio_client import StorageProvider
from app.infra.worker_queue import Claim, Queue, Task, Timer, enqueue, finish, ticks

logger = logging.getLogger(__name__)
COVERAGE = {
    "metadata": "metadata.dump", "database_properties": backup_database.FILENAME,
    "files": "app-data.tar", "objects": "objects",
}
FORMAT = 3
UNSUPPORTED_OBJECT_HEADERS = {
    "cache-control", "content-disposition", "content-encoding", "content-language", "expires",
    "x-amz-website-redirect-location",
}


def queue_backup(queue: Queue, interval_seconds: int) -> None:
    if not interval_seconds or queue.factory.kw["bind"].dialect.name != "postgresql":
        return
    clock = queue.clock()
    now = ticks(clock)
    with queue.factory.begin() as db:
        db.execute(insert(Timer).values(
            name="backup", interval_seconds=interval_seconds,
            next_run_at=now + interval_seconds * 1000,
        ).on_conflict_do_nothing())
        timer = db.scalar(select(Timer).where(Timer.name == "backup").with_for_update(skip_locked=True))
        if timer is None:
            return
        if timer.interval_seconds != interval_seconds:
            timer.interval_seconds = interval_seconds
            timer.next_run_at = now + interval_seconds * 1000
            return
        if timer.next_run_at > now:
            return
        if timer.last_task_id is not None:
            last = db.get(Task, timer.last_task_id)
            if last is not None and last.state in {"QUEUED", "RUNNING"}:
                return
        timer.last_task_id = enqueue(db, 0, "backup", {"due_at": timer.next_run_at}, now=clock)
        timer.next_run_at = now + interval_seconds * 1000


def pg_tools(settings: Settings) -> tuple[dict[str, str], str]:
    url = make_url(settings.database_url.get_secret_value())
    if url.get_backend_name() not in {"postgresql", "postgres"} or not url.database:
        raise ValueError("在线备份要求 PostgreSQL")
    connect = {
        "dbname": url.database, "user": url.username or "", "password": url.password or "",
        "host": url.host or "", "port": str(url.port or 5432),
        "sslmode": str(url.query.get("sslmode", "prefer")),
        "connect_timeout": "10",
    }
    subprocess_env = os.environ.copy()
    for key, value in connect.items():
        subprocess_env["PG" + ("DATABASE" if key == "dbname" else key.upper())] = value
    bundle = Path("/opt/pg-client")
    if bundle.is_dir():
        subprocess_env["PATH"] = str(bundle / "bin") + os.pathsep + subprocess_env["PATH"]
        subprocess_env["LD_LIBRARY_PATH"] = str(bundle / "lib")
    return subprocess_env, make_conninfo(**connect)


def dump_database(settings: Settings, archive: Path) -> set[str]:
    env, connection = pg_tools(settings)
    with psycopg.connect(connection) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = db.execute("SELECT pg_export_snapshot()").fetchone()
        assert snapshot is not None
        backup_database.capture(db, settings, archive)
        with (archive / COVERAGE["metadata"]).open("wb") as dump:
            subprocess.run(
                ["pg_dump", "--format=custom", "--snapshot", snapshot[0], "--lock-wait-timeout=10s"],
                env=env, stdout=dump, stderr=subprocess.DEVNULL, check=True,
            )
        names = db.execute("""
            SELECT 'enterprise-docs/' || s.workspace_id || '/' || d.object_key
            FROM kb_document d JOIN kb_space s ON s.id = d.space_id
            UNION SELECT 'enterprise-docs/' || workspace_id || '/' || object_key
            FROM analytics_settlement_attachment
            UNION SELECT 'fde-archive/' || workspace_id || '/' || object_id
            FROM fde_archive_attachment
            UNION SELECT storage_key FROM ingestion_batch WHERE storage_key IS NOT NULL
            UNION SELECT storage_key FROM ingestion_gap_supplement WHERE storage_key IS NOT NULL
        """)
        expected = {str(row[0]) for row in names}
    subprocess.run(
        ["pg_restore", "--list", str(archive / COVERAGE["metadata"])], env=env,
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return expected


def object_client(settings: Settings) -> Minio:
    return Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key.get_secret_value(),
        secret_key=settings.minio_secret_key.get_secret_value(),
        secure=settings.minio_secure,
    )


def object_filename(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def object_properties(headers: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    normalized = {key.lower(): value for key, value in headers.items()}
    if UNSUPPORTED_OBJECT_HEADERS.intersection(normalized) or any(
        name.startswith(("x-amz-object-lock-", "x-amz-server-side-encryption")) for name in normalized
    ) or normalized.get("x-amz-storage-class", "STANDARD") != "STANDARD":
        raise ValueError("配置桶含有在线归档范围之外的对象属性")
    metadata = {key: value for key, value in normalized.items() if key.startswith("x-amz-meta-")}
    return normalized.get("content-type", "application/octet-stream"), metadata


def current_objects(client: Minio, bucket: str) -> dict[str, Object]:
    buckets = {item.name for item in client.list_buckets()}
    if not buckets.issubset({bucket}):
        raise ValueError("对象存储存在在线归档范围之外的桶")
    if not buckets:
        return {}
    versioning = client.get_bucket_versioning(bucket)
    if versioning.status or versioning.mfa_delete:
        raise ValueError("在线归档不支持对象桶版本或多因素删除配置")
    for check, absent in (
        (client.get_bucket_policy, "NoSuchBucketPolicy"),
        (client.get_object_lock_config, "ObjectLockConfigurationNotFoundError"),
    ):
        try:
            check(bucket)
        except S3Error as error:
            if error.code != absent:
                raise
        else:
            raise ValueError("在线归档不支持额外桶策略或对象保留规则")
    notifications = client.get_bucket_notification(bucket)
    if (
        notifications.cloud_func_config_list or notifications.queue_config_list
        or notifications.topic_config_list or client.get_bucket_replication(bucket)
        or client.get_bucket_lifecycle(bucket) or client.get_bucket_encryption(bucket)
        or client.get_bucket_tags(bucket)
    ):
        raise ValueError("对象桶存在在线归档范围之外的配置")
    objects = {}
    for item in client.list_objects(bucket, recursive=True, include_version=True):
        name = item.object_name
        if not name or name in objects or item.is_delete_marker or item.version_id not in (None, "null"):
            raise ValueError("对象桶含历史版本、删除标记或无效对象键")
        parts = name.split("/", 2)
        if len(parts) != 3 or StorageProvider.object_key(*parts) != name:
            raise ValueError("配置桶包含应用范围之外的对象键")
        if client.get_object_tags(bucket, name):
            raise ValueError("配置桶含有在线归档范围之外的对象标签")
        details = client.stat_object(bucket, name)
        if (details.size, details.etag) != (item.size, item.etag):
            raise ValueError("对象在覆盖范围检查期间发生变化")
        object_properties(details.metadata or {})
        objects[name] = details
    return objects


def inventory_digest(objects: dict[str, Object]) -> str:
    content = sorted(
        (name, item.size, item.etag, object_properties(item.metadata or {})) for name, item in objects.items()
    )
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def copy_objects(settings: Settings, target: Path, expected: set[str]) -> None:
    target.mkdir()
    index = []
    if settings.storage_backend == "minio":
        client = object_client(settings)
        bucket = settings.minio_bucket
        objects = current_objects(client, bucket)
        for name, item in objects.items():
            response = client.get_object(bucket, name, request_headers={"If-Match": f'"{item.etag}"'})
            try:
                content_type, metadata = object_properties(response.headers)
                if (content_type, metadata) != object_properties(item.metadata or {}):
                    raise ValueError("对象属性在归档期间变化")
                with (target / object_filename(name)).open("wb") as output:
                    shutil.copyfileobj(response, output, length=1024 * 1024)
                    if item.size != output.tell():
                        raise ValueError("归档对象大小已变化")
                index.append({"key": name, "content_type": content_type, "metadata": metadata})
            finally:
                response.close()
                response.release_conn()
        checked = current_objects(client, bucket)
        common = {name: checked[name] for name in objects.keys() & checked.keys()}
        if inventory_digest(objects) != inventory_digest(common):
            raise ValueError("对象范围在归档期间变化")
        if expected.difference(row["key"] for row in index):
            raise ValueError("数据库快照引用的对象未完整归档")
    (target / "index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")


def local_root(settings: Settings) -> str:
    return settings.storage_local_root.resolve().relative_to(Path("/data").resolve()).as_posix()


def check_local_references(archive: Path, root: str, expected: set[str]) -> None:
    required = {(PurePosixPath(root) / name).as_posix() for name in expected}
    with tarfile.open(archive, "r:") as tar:
        for entry in tar:
            if entry.isfile():
                required.discard(entry.name)
    if required:
        raise ValueError("数据库快照引用的本地文件未完整归档")


def copy_files(settings: Settings, archive: Path, expected: set[str]) -> None:
    data = Path("/data")
    with tarfile.open(archive, "w") as tar:
        def checked(entry: tarfile.TarInfo) -> tarfile.TarInfo:
            if not (entry.isdir() or entry.isfile()) or Path(entry.name).parts[0].startswith(".makb-restore-"):
                raise ValueError("应用卷有不支持的条目或待核对恢复现场")
            if entry.name.endswith(".duckdb.wal"):
                raise ValueError("旧 DuckDB 源仍在写入")
            return entry

        for child in sorted(data.iterdir()):
            tar.add(child, arcname=child.name, filter=checked)
    if settings.storage_backend == "local":
        check_local_references(archive, local_root(settings), expected)


def checksums(root: Path) -> bytes:
    lines = []
    for path in sorted(root.rglob("*"), key=lambda entry: entry.relative_to(root).as_posix()):
        if path.is_symlink() or path.is_junction() or not (path.is_dir() or path.is_file()):
            raise ValueError("备份归档含不支持的文件")
        name = path.relative_to(root).as_posix()
        if path.is_dir() or name == "SHA256SUMS":
            continue
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        lines.append(f"{digest}  {name}\n")
    return "".join(lines).encode("utf-8")


def verify(archive: Path) -> dict:
    if (archive / "SHA256SUMS").read_bytes() != checksums(archive):
        raise ValueError("在线备份校验失败")
    manifest = json.loads((archive / "manifest.json").read_bytes())
    if (manifest.get("format"), manifest.get("mode"), manifest.get("coverage")) != (FORMAT, "compose", COVERAGE):
        raise ValueError("在线备份版本或覆盖清单无效")
    for key in ("metadata", "database_properties", "files"):
        if not (archive / COVERAGE[key]).stat().st_size:
            raise ValueError("在线备份缺少数据库或文件归档")
    return manifest


def create(
    settings: Settings, root: Path, name: str, *,
    publish: Callable[[Path | None, Path], None] | None = None,
) -> Path:
    os.umask(0o077)
    root.mkdir(parents=True, exist_ok=True)
    final = root / name
    if final.is_dir():
        verify(final)
        if publish is not None:
            publish(None, final)
        return final
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=root) as staging:
        archive = Path(staging)
        expected = dump_database(settings, archive)
        copy_objects(settings, archive / COVERAGE["objects"], expected)
        copy_files(settings, archive / COVERAGE["files"], expected)
        (archive / "manifest.json").write_text(json.dumps({
            "format": FORMAT, "mode": "compose", "coverage": COVERAGE, "metadata_kind": "pg_dump",
            "storage_backend": settings.storage_backend,
            "bucket": settings.minio_bucket if settings.storage_backend == "minio" else None,
            "local_root": local_root(settings) if settings.storage_backend == "local" else None,
            "references": sorted(expected),
        }), encoding="utf-8")
        (archive / "SHA256SUMS").write_bytes(checksums(archive))
        verify(archive)
        if publish is None:
            archive.rename(final)
        else:
            publish(archive, final)
    return final


def check_object_archive(settings: Settings, archive: Path) -> dict[str, dict]:
    manifest = verify(archive)
    if manifest["storage_backend"] != settings.storage_backend:
        raise ValueError("备份对象存储类型与部署配置不一致")
    files = archive / COVERAGE["objects"]
    index = json.loads((files / "index.json").read_bytes())
    if settings.storage_backend == "local":
        if manifest["bucket"] is not None or index:
            raise ValueError("本机文件归档包含意外的对象桶配置")
        root = local_root(settings)
        if manifest.get("local_root") != root:
            raise ValueError("归档文件根目录与恢复目标不一致")
        check_local_references(archive / COVERAGE["files"], root, set(manifest["references"]))
        return {}
    if manifest["bucket"] != settings.minio_bucket:
        raise ValueError("归档对象桶与恢复目标不一致")
    objects = {row["key"]: row for row in index}
    entries = {"index.json", *(object_filename(name) for name in objects)}
    if (
        len(objects) != len(index) or set(manifest["references"]) - objects.keys()
        or entries != {path.name for path in files.iterdir() if path.is_file()}
    ):
        raise ValueError("归档对象或数据库引用清单不一致")
    for name in objects:
        parts = name.split("/", 2)
        if len(parts) != 3 or StorageProvider.object_key(*parts) != name:
            raise ValueError("归档含超出应用范围的对象")
    return objects


def object_preflight(settings: Settings, archive: Path) -> str:
    check_object_archive(settings, archive)
    if settings.storage_backend == "local":
        return "local"
    return inventory_digest(current_objects(object_client(settings), settings.minio_bucket))


def restore_objects(settings: Settings, archive: Path, expected: str) -> None:
    objects = check_object_archive(settings, archive)
    if settings.storage_backend == "local":
        return
    client = object_client(settings)
    bucket = settings.minio_bucket
    current = current_objects(client, bucket)
    if expected != inventory_digest(current):
        raise ValueError("目标桶在恢复检查后发生变化")
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)
    for name, row in objects.items():
        path = archive / COVERAGE["objects"] / object_filename(name)
        client.fput_object(bucket, name, str(path), content_type=row["content_type"], metadata=row["metadata"])
    for name in sorted(current.keys() - objects.keys()):
        client.remove_object(bucket, name)
    restored = current_objects(client, bucket)
    if restored.keys() != objects.keys() or any(
        object_properties(restored[name].metadata or {}) != (row["content_type"], row["metadata"])
        or restored[name].size != (archive / COVERAGE["objects"] / object_filename(name)).stat().st_size
        for name, row in objects.items()
    ):
        raise ValueError("对象回灌结果与归档不符")


def execute_backup(settings: Settings, queue: Queue, claim: Claim) -> None:
    name = f"backup-scheduled-{claim.id}-{int(claim.payload['due_at'])}"

    def publish(staging: Path | None, final: Path) -> None:
        with queue.factory.begin() as db:
            task = queue.owned(db, claim)
            if task is None:
                return
            if staging is not None:
                staging.rename(final)
            task.result = {"archive": final.name}
            finish(task, "SUCCEEDED")

    try:
        create(settings, settings.worker_backup_root, name, publish=publish)
    except Exception as error:  # noqa: BLE001 - 外部组件异常可能包含连接串，不转发正文。
        logger.error("定时备份失败 id=%d attempt=%d kind=%s", claim.id, claim.attempt, type(error).__name__)
        queue.fail(claim, f"备份失败 {type(error).__name__}", retryable=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=(
        "create", "stream", "object-preflight", "restore-objects",
        "create-database", "restore-database-properties", "database-access",
    ))
    parser.add_argument("path", type=Path)
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    try:
        settings = Settings()  # pyright: ignore[reportCallIssue]
        if args.action == "create":
            print(create(settings, args.path, f"backup-{uuid4().hex}"))
        elif args.action == "stream":
            with tempfile.TemporaryDirectory(prefix=".manual-", dir=args.path) as staging:
                archive = create(settings, Path(staging), "snapshot")
                with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
                    for entry in sorted(archive.iterdir()):
                        tar.add(entry, arcname=entry.name)
        elif args.action == "object-preflight":
            print(object_preflight(settings, args.path))
        elif args.action == "restore-objects" and args.value:
            restore_objects(settings, args.path, args.value)
        elif args.action in {"create-database", "restore-database-properties"} and args.value:
            verify(args.path)
            print(backup_database.commands(
                settings, args.path, args.value, create=args.action == "create-database",
            ), end="")
        elif args.action == "database-access" and args.value:
            verify(args.path)
            backup_database.check_access(settings, args.path, args.value, pg_tools(settings)[1])
        else:
            parser.error("缺少恢复目标参数")
    except Exception as error:  # noqa: BLE001 - 运维命令不回显连接参数与对象键。
        print(f"在线备份操作失败 {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
