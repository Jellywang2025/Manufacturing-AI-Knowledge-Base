import io
import re
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path, PureWindowsPath
from threading import Lock

from minio import Minio
from minio.error import S3Error

from app.core.config import Settings

NAMESPACES = frozenset({"fde-archive", "raw-uploads", "enterprise-docs"})


def validate_workspace_segment(workspace_id: str | int) -> str:
    value = str(workspace_id)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value):
        raise ValueError("无效的工作空间 ID")
    if re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[1-9]", value):
        raise ValueError("无效的工作空间 ID")
    return value


class StorageProvider(ABC):
    @staticmethod
    def object_key(namespace: str, workspace_id: str | int, relative_key: str) -> str:
        if namespace not in NAMESPACES:
            raise ValueError("无效的对象命名空间")
        for part in relative_key.split("/"):
            if (
                not part
                or part in {".", ".."}
                or part.endswith((".", " "))
                or re.search(r'[\\:<>"|?*\x00-\x1f\x7f]', part)
                or PureWindowsPath(part).is_reserved()
            ):
                raise ValueError("对象键必须是合法的相对路径")
        return f"{namespace}/{validate_workspace_segment(workspace_id)}/{relative_key}"

    @abstractmethod
    def put(
        self,
        namespace: str,
        workspace_id: str | int,
        relative_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str: ...

    @abstractmethod
    def get(self, namespace: str, workspace_id: str | int, relative_key: str) -> bytes: ...

    @abstractmethod
    def exists(self, namespace: str, workspace_id: str | int, relative_key: str) -> bool: ...

    @abstractmethod
    def delete(self, namespace: str, workspace_id: str | int, relative_key: str) -> None: ...


class LocalFsStorageProvider(StorageProvider):
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = self.root.joinpath(*key.split("/"))
        # 托管目录中的链接不得穿透命名空间或企业工作空间。
        if path.resolve() != path or any(
            part.is_symlink() or part.is_junction()
            for part in (path, *path.parents)
            if part.is_relative_to(self.root)
        ):
            raise ValueError("对象路径不可指向链接或外部目录")
        return path

    def put(
        self,
        namespace: str,
        workspace_id: str | int,
        relative_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        key = self.object_key(namespace, workspace_id, relative_key)
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                temporary.replace(path)
            finally:
                stream.close()
                temporary.unlink(missing_ok=True)
        return key

    def get(self, namespace: str, workspace_id: str | int, relative_key: str) -> bytes:
        return self._path(self.object_key(namespace, workspace_id, relative_key)).read_bytes()

    def exists(self, namespace: str, workspace_id: str | int, relative_key: str) -> bool:
        return self._path(self.object_key(namespace, workspace_id, relative_key)).is_file()

    def delete(self, namespace: str, workspace_id: str | int, relative_key: str) -> None:
        self._path(self.object_key(namespace, workspace_id, relative_key)).unlink(missing_ok=True)


class MinioStorageProvider(StorageProvider):
    def __init__(self, client: Minio, bucket: str):
        self._client = client
        self._bucket = bucket
        self._ready = False
        self._lock = Lock()

    def _ensure_bucket(self) -> None:
        with self._lock:
            if not self._ready and not self._client.bucket_exists(self._bucket):
                try:
                    self._client.make_bucket(self._bucket)
                except S3Error as exc:
                    if exc.code != "BucketAlreadyOwnedByYou":
                        raise
            self._ready = True

    def put(
        self,
        namespace: str,
        workspace_id: str | int,
        relative_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        key = self.object_key(namespace, workspace_id, relative_key)
        self._ensure_bucket()
        self._client.put_object(
            self._bucket, key, io.BytesIO(data), len(data), content_type=content_type
        )
        return key

    def get(self, namespace: str, workspace_id: str | int, relative_key: str) -> bytes:
        key = self.object_key(namespace, workspace_id, relative_key)
        self._ensure_bucket()
        try:
            response = self._client.get_object(self._bucket, key)
        except S3Error as exc:
            if exc.code == "NoSuchKey":
                raise FileNotFoundError(key) from None
            raise
        try:
            return response.data
        finally:
            response.close()
            response.release_conn()

    def exists(self, namespace: str, workspace_id: str | int, relative_key: str) -> bool:
        key = self.object_key(namespace, workspace_id, relative_key)
        try:
            self._client.stat_object(self._bucket, key)
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchBucket"}:
                return False
            raise
        return True

    def delete(self, namespace: str, workspace_id: str | int, relative_key: str) -> None:
        key = self.object_key(namespace, workspace_id, relative_key)
        self._ensure_bucket()
        self._client.remove_object(self._bucket, key)


def create_storage_provider(settings: Settings | None = None) -> StorageProvider:
    settings = settings or Settings()  # pyright: ignore[reportCallIssue]
    if settings.storage_backend == "local":
        return LocalFsStorageProvider(settings.storage_local_root)
    client = Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key.get_secret_value(),
        secret_key=settings.minio_secret_key.get_secret_value(),
        secure=settings.minio_secure,
    )
    return MinioStorageProvider(client, settings.minio_bucket)
