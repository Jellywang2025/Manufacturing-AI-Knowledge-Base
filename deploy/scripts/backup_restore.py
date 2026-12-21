import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

# 在应用镜像内复用 Python，离线读写两个具名卷并保留 Linux 文件所有者。
VOLUME_SCRIPT = r"""
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

action, key, variant = sys.argv[1:]
roots = [Path("/state") / name for name in ("app-data", "minio-data")]
if variant == "online-local":
    roots = roots[:1]
archive_dir = Path("/archive")
prefix = ".makb-restore-"

def checked_member(member):
    name = Path(member.name)
    if not (member.isdir() or member.isfile()) or name.is_absolute() or ".." in name.parts:
        raise ValueError(f"数据卷归档含不支持的条目：{member.name}")
    if name.parts and name.parts[0].startswith(prefix):
        raise ValueError(f"数据卷归档含恢复工作目录：{member.name}")
    return member

if any(any(root.glob(prefix + "*")) for root in roots):
    raise SystemExit("数据卷含有待处理的恢复现场")

if action == "backup":
    for root in roots:
        with tarfile.open(archive_dir / (root.name + ".tar"), "w") as archive:
            for child in sorted(root.iterdir()):
                archive.add(child, arcname=child.name, filter=checked_member)
    raise SystemExit(0)

staging = []
moves = []

def move(source, destination):
    source.rename(destination)
    moves.append((source, destination))

def rollback():
    for source, destination in reversed(moves):
        destination.rename(source)

try:
    for root in roots:
        stage = root / (prefix + key)
        stage.mkdir(mode=0o700)
        staging.append(stage)
        incoming = stage / "incoming"
        incoming.mkdir()
        (stage / "previous").mkdir()
        if variant == "online-minio" and root.name == "minio-data":
            # 离线复制当前目标卷作为回灌工作副本。旧桶和服务配置保留至确认提交。
            for child in sorted(root.iterdir()):
                if child != stage:
                    subprocess.run(["cp", "-a", "--", str(child), str(incoming)], check=True)
            continue
        with tarfile.open(archive_dir / (root.name + ".tar"), "r:") as archive:
            archive.extractall(incoming, members=(checked_member(member) for member in archive),
                               numeric_owner=True, filter="tar")
    for root, stage in zip(roots, staging, strict=True):
        for child in sorted(root.iterdir()):
            if child != stage:
                move(child, stage / "previous" / child.name)
        for child in sorted((stage / "incoming").iterdir()):
            move(child, root / child.name)
except BaseException:
    rollback()
    for stage in staging:
        shutil.rmtree(stage)
    raise

print("ready", flush=True)
decision = sys.stdin.readline().strip()
if decision == "rollback":
    # 新态服务可能已经修改卷内容。先移走整个新态，再逐项恢复旧态。
    for root, stage in zip(roots, staging, strict=True):
        rejected = stage / "rejected"
        rejected.mkdir()
        for child in sorted(root.iterdir()):
            if child != stage:
                child.rename(rejected / child.name)
        for child in sorted((stage / "previous").iterdir()):
            child.rename(root / child.name)
elif decision != "commit":
    # 控制进程中断时保留原文件，以免与可能已切换的数据库失配。
    raise SystemExit("恢复未收到提交或回滚指令，已保留各卷 previous 目录")
for stage in staging:
    try:
        shutil.rmtree(stage)
    except OSError as error:
        print(f"警告：数据卷临时目录待清理：{stage}：{error}", file=sys.stderr)
"""

COVERAGE = {
    "local": {"metadata": "metadata", "duckdb": "duckdb", "objects": "objects"},
    "compose": {"metadata": "metadata.dump", "duckdb": "app-data.tar", "objects": "minio-data.tar"},
}
LOCAL_COVERAGE = {"metadata": "metadata", "objects": "objects"}
ONLINE_COVERAGE = {
    "metadata": "metadata.dump", "database_properties": "database-properties.enc",
    "files": "app-data.tar", "objects": "objects",
}


DEFAULT_COMPOSE_WAIT = 90
NANOSECONDS_PER_SECOND = 1_000_000_000


class RecoveryRequired(RuntimeError):
    pass


def env_path(name, default=None):
    value = os.environ.get(name) or default
    if value is None:
        raise ValueError(f"请配置 {name}")
    path = Path(value).absolute()
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"{name} 不支持链接路径")
    return path.resolve()


def ensure_disjoint(*paths):
    for index, left in enumerate(paths):
        for right in paths[index + 1:]:
            if left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError(f"备份归档与各数据目录须相互独立：{left}、{right}")


def check_entry(path):
    if path.is_symlink() or path.is_junction() or not (path.is_file() or path.is_dir()):
        raise ValueError(f"不支持链接或特殊文件：{path}")


def file_entries(root):
    # 校验清单按可跨平台复现的相对路径排序，避免 Windows 路径的大小写折叠排序。
    for path in sorted(root.rglob("*"), key=lambda entry: entry.relative_to(root).as_posix()):
        check_entry(path)
        if path.is_file():
            yield path


def checksums(root):
    lines = []
    for path in file_entries(root):
        name = path.relative_to(root).as_posix()
        if name == "SHA256SUMS":
            continue
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        escaped = name.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        marker = "\\" if escaped != name else ""
        lines.append(f"{marker}{digest}  {escaped}\n")
    return "".join(lines).encode("utf-8")


def verify_archive(archive, mode):
    sums = archive / "SHA256SUMS"
    if not sums.is_file() or sums.is_symlink() or sums.read_bytes() != checksums(archive):
        raise ValueError("SHA256SUMS 缺失或校验失败")
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    online = manifest.get("format") == 3 and mode == "compose"
    if (manifest.get("format") != 1 and not online) or manifest.get("mode") != mode:
        raise ValueError("备份版本或模式与当前恢复命令不匹配")
    coverage = ONLINE_COVERAGE if online else COVERAGE[mode]
    if mode == "local" and manifest.get("coverage") == LOCAL_COVERAGE:
        coverage = LOCAL_COVERAGE
    if manifest.get("coverage") != coverage:
        raise ValueError("备份清单不完整")
    for name in coverage.values():
        path = archive / name
        if (mode == "local" and name in ("duckdb", "objects")) or (online and name == "objects"):
            if path.is_dir():
                continue
        elif path.is_file() and path.stat().st_size:
            continue
        raise ValueError(f"备份归档缺少有效的 {name}")
    return manifest


@contextmanager
def operation_lock(lock):
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"备份恢复正在执行或有待核对现场：{lock}") from None
    retain = False
    try:
        yield
    except RecoveryRequired:
        retain = True
        print(f"已保留恢复锁：{lock}", file=sys.stderr)
        raise
    finally:
        if not retain:
            try:
                lock.rmdir()
            except OSError as error:
                print(f"警告：备份恢复锁待清理：{lock}：{error}", file=sys.stderr)


def sqlite_snapshot(source, target):
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live,
        closing(sqlite3.connect(target)) as snapshot,
    ):
        live.backup(snapshot)
        if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite 元数据库快照完整性检查失败")


def remove_staging(stage):
    def clear_readonly(remove, path, error):
        entry = Path(path)
        if (os.name != "nt" or not isinstance(error, PermissionError)
                or remove not in (os.unlink, os.rmdir) or entry.is_symlink() or entry.is_junction()):
            raise error
        os.chmod(entry, stat.S_IWRITE | stat.S_IREAD)
        remove(path)

    try:
        shutil.rmtree(stage, onexc=clear_readonly)
    except OSError as error:
        print(f"警告：恢复临时目录待清理：{stage}：{error}", file=sys.stderr)


class LocalState:
    def __init__(self):
        self.metadata = env_path("BACKUP_METADATA_FILE")
        self.duckdb = env_path("DUCKDB_DATA_DIR") if os.environ.get("DUCKDB_DATA_DIR") else None
        self.objects = env_path("STORAGE_LOCAL_ROOT", "data/objects")
        self.lock = self.metadata.parent / (self.metadata.name + ".makb-backup-lock")

    def guard(self, archive):
        ensure_disjoint(*(path for path in (archive, self.metadata, self.duckdb, self.objects)
                          if path is not None))
        for path in (self.duckdb, self.objects):
            if path is not None and path.exists() and not path.is_dir():
                raise ValueError(f"数据目录无效：{path}")
        if self.metadata.exists() and not self.metadata.is_file():
            raise ValueError(f"元数据库文件无效：{self.metadata}")

    def backup(self, archive):
        check_entry(self.metadata)
        if self.duckdb is not None and not self.duckdb.is_dir():
            raise ValueError(f"DuckDB 数据目录不存在，请检查 DUCKDB_DATA_DIR：{self.duckdb}")
        kind = os.environ.get("BACKUP_METADATA_KIND", "sqlite")
        if kind == "sqlite":
            sqlite_snapshot(self.metadata, archive / "metadata")
        elif kind == "dump":
            shutil.copyfile(self.metadata, archive / "metadata")
        else:
            raise ValueError("BACKUP_METADATA_KIND 仅支持 sqlite 或 dump")

        if self.duckdb is not None:
            duckdb = archive / "duckdb"
            duckdb.mkdir()
            for path in file_entries(self.duckdb):
                if path.name.endswith(".duckdb.wal"):
                    raise ValueError(f"请停止 DuckDB 写入并完成检查点后再备份：{path}")
                if path.suffix == ".duckdb":
                    target = duckdb / path.relative_to(self.duckdb)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
        objects = archive / "objects"
        if self.objects.exists():
            list(file_entries(self.objects))
            shutil.copytree(self.objects, objects)
        else:
            objects.mkdir()
        return kind

    def restore(self, archive, manifest):
        kind = manifest.get("metadata_kind")
        if kind not in ("sqlite", "dump"):
            raise ValueError("元数据库备份类型无效")
        staging = []
        changes = []
        completed = []

        def move(source, target):
            source.rename(target)
            completed.append((source, target))

        targets = {"metadata": self.metadata, "objects": self.objects}
        if "duckdb" in manifest["coverage"]:
            if self.duckdb is None:
                raise ValueError("旧版离线归档含 DuckDB，请显式配置 DUCKDB_DATA_DIR")
            targets["duckdb"] = self.duckdb
        try:
            for name, target in targets.items():
                target.parent.mkdir(parents=True, exist_ok=True)
                stage = Path(tempfile.mkdtemp(prefix=".makb-restore-", dir=target.parent))
                staging.append(stage)
                incoming = stage / "incoming"
                if name == "metadata":
                    shutil.copyfile(archive / name, incoming)
                    if kind == "sqlite":
                        with closing(sqlite3.connect(incoming.as_uri() + "?mode=ro", uri=True)) as db:
                            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                                raise ValueError("SQLite 恢复文件完整性检查失败")
                        for suffix in ("-wal", "-shm", "-journal"):
                            entry = target.with_name(target.name + suffix)
                            changes.append((entry, None, stage / ("previous" + suffix)))
                else:
                    shutil.copytree(archive / name, incoming)
                changes.append((target, incoming, stage / "previous"))
            for target, incoming, previous in changes:
                if target.exists() or target.is_symlink():
                    move(target, previous)
                if incoming is not None:
                    move(incoming, target)
        except BaseException:
            try:
                for source, target in reversed(completed):
                    target.rename(source)
            except OSError as error:
                raise RecoveryRequired(f"回滚失败，保留恢复目录 {staging}：{error}") from error
            raise
        finally:
            if not isinstance(sys.exception(), RecoveryRequired):
                for stage in staging:
                    remove_staging(stage)


def run(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def container_environment(container):
    return dict(item.split("=", 1) for item in (container["Config"].get("Env") or []) if "=" in item)


def healthcheck_wait_seconds(probe):
    if not probe or not probe.get("Test") or probe["Test"][0] == "NONE":
        return DEFAULT_COMPOSE_WAIT
    interval = probe.get("Interval") or 30 * NANOSECONDS_PER_SECOND
    timeout = probe.get("Timeout") or 30 * NANOSECONDS_PER_SECOND
    start_period = probe.get("StartPeriod") or 0
    start_interval = probe.get("StartInterval") or 5 * NANOSECONDS_PER_SECOND
    retries = probe.get("Retries") or 3
    # 启动宽限结束时可能仍有一次探测在执行，随后给正常探测留出完整重试窗口。
    window = start_period + max(start_interval, interval) + (retries - 1) * interval + (retries + 1) * timeout
    # Compose 轮询须能读到最后一次探测的状态。
    return max(DEFAULT_COMPOSE_WAIT, math.ceil(window / NANOSECONDS_PER_SECOND) + 1)


class ComposeState:
    def __init__(self, deploy_dir):
        env_file = env_path("BACKUP_ENV_FILE", deploy_dir / ".env")
        self.compose = ["docker", "compose", "-f", str(deploy_dir / "docker-compose.yml"),
                        "--env-file", str(env_file)]
        if os.environ.get("BACKUP_COMPOSE_OVERRIDE"):
            self.compose.extend(("-f", str(env_path("BACKUP_COMPOSE_OVERRIDE"))))
        containers = {}
        for name in ("app", "postgres", "minio"):
            result = run([*self.compose, "ps", "-a", "-q", name], capture_output=True, text=True)
            ids = result.stdout.split()
            if len(ids) != 1:
                raise ValueError(f"Compose 须已有一个 {name} 容器，请先完成初始化")
            containers[name] = json.loads(run(
                ["docker", "inspect", ids[0]], capture_output=True, text=True,
            ).stdout)[0]
        self.image = containers["app"]["Image"]
        services = run([*self.compose, "config", "--services"], capture_output=True, text=True).stdout.split()
        self.has_worker = "worker" in services
        self.worker_wait = DEFAULT_COMPOSE_WAIT
        self.writers = {name: [containers[name]["Id"]] for name in ("app", "minio")}
        if self.has_worker:
            worker = run([*self.compose, "ps", "-a", "-q", "worker"], capture_output=True, text=True).stdout.split()
            if not worker:
                raise ValueError("Compose 须已有 worker 容器，请先完成初始化")
            self.writers = {"worker": worker, **self.writers}
        self.mounts = {}
        for name in ("app", "minio"):
            data = next((item for item in containers[name]["Mounts"] if item["Destination"] == "/data"), None)
            if data is None or data["Type"] != "volume":
                raise ValueError(f"{name} 的 /data 须使用 Compose 具名卷")
            self.mounts[name] = data["Name"]
        if len(set(self.mounts.values())) != len(self.mounts):
            raise ValueError("app 和 minio 的 /data 须使用独立具名卷")
        app = container_environment(containers["app"])
        self.storage_backend = app["STORAGE_BACKEND"]
        database = urlsplit(app["DATABASE_URL"])
        if database.scheme.split("+")[0] != "postgresql" or database.hostname != "postgres":
            raise ValueError("应用元数据库须位于当前 Compose 的 postgres 服务")
        if app["STORAGE_BACKEND"] == "minio" and urlsplit("//" + app["MINIO_ENDPOINT"]).hostname != "minio":
            raise ValueError("对象存储须位于当前 Compose 的 minio 服务")
        paths = [app["DUCKDB_DATA_DIR"]] if app.get("DUCKDB_DATA_DIR") else []
        if app["STORAGE_BACKEND"] == "local":
            paths.append(app["STORAGE_LOCAL_ROOT"])
        for value in paths:
            path = PurePosixPath(value)
            if not path.is_relative_to("/data") or ".." in path.parts:
                raise ValueError("DuckDB 和应用本地对象目录须在 app 的 /data 卷内")
        pg = container_environment(containers["postgres"])
        self.database, self.user = unquote(database.path.removeprefix("/")), pg["POSTGRES_USER"]
        if not self.database or self.database in ("template0", "template1"):
            raise ValueError("Compose 应用元数据库名称无效")
        self.container = containers["postgres"]["Id"]
        if not containers["postgres"]["State"]["Running"]:
            raise ValueError("postgres 服务须处于运行状态")
        self.lock = Path(tempfile.gettempdir()) / f"makb-{containers['app']['Id']}.lock"

    def guard(self, archive):
        # Docker --mount 使用逗号分隔字段。
        if any(value in str(archive) for value in (",", "\n", "\r", '"')):
            raise ValueError("Compose 备份路径不能含逗号、双引号或换行")

    def pg(self, executable, *args, **kwargs):
        return run(["docker", "exec", "-i", self.container, executable,
                    "--username", self.user, *args], **kwargs)

    def start_services(self, *services):
        waiting_for_worker = "worker" in services
        scale = ["--scale", f"worker={len(self.writers['worker'])}"] if waiting_for_worker else []
        timeout = self.worker_wait if waiting_for_worker else DEFAULT_COMPOSE_WAIT
        run([*self.compose, "up", "--detach", "--no-deps", "--no-recreate",
             "--no-build", "--wait", "--wait-timeout", str(timeout), *scale, *services], stdout=sys.stderr)

    @staticmethod
    def status(container):
        return run(["docker", "inspect", "--format", "{{.State.Status}}", container],
                   capture_output=True, text=True).stdout.strip()

    @contextmanager
    def offline(self):
        stopped = []
        retain = False
        try:
            for service, containers in self.writers.items():
                states = {self.status(container) for container in containers}
                if not states.issubset({"running", "restarting", "created", "exited"}):
                    raise ValueError(f"{service} 状态不支持离线维护：{', '.join(sorted(states))}")
                if states & {"running", "restarting"}:
                    if service == "worker":
                        # 恢复使用 --no-recreate，以各现存副本的实际探针为准。
                        probes = run(
                            ["docker", "inspect", "--format", "{{json .Config.Healthcheck}}", *containers],
                            capture_output=True, text=True, encoding="utf-8",
                        ).stdout.splitlines()
                        self.worker_wait = max(healthcheck_wait_seconds(json.loads(probe)) for probe in probes)
                    stopped.append(service)
                    run([*self.compose, "stop", service], stdout=sys.stderr)
            yield stopped
        except RecoveryRequired:
            retain = True
            print("已保留恢复现场，请核对应用与 MinIO 的停机状态。", file=sys.stderr)
            raise
        finally:
            if not retain:
                for service in reversed(stopped):
                    self.start_services(service)

    def volume_command(self, action, archive, key, variant="legacy"):
        readonly = ",readonly" if action == "restore" else ""
        source_readonly = ",readonly" if action == "backup" else ""
        return [
            "docker", "run", "--rm", "-i", "--network", "none", "--user", "0:0",
            "--mount", f"type=bind,source={archive},target=/archive{readonly}",
            "--mount", f"type=volume,source={self.mounts['app']},target=/state/app-data{source_readonly}",
            "--mount", f"type=volume,source={self.mounts['minio']},target=/state/minio-data{source_readonly}",
            "--entrypoint", "python", self.image, "-u", "-c", VOLUME_SCRIPT, action, key, variant,
        ]

    def backup(self, archive):
        if self.has_worker:
            running = next((container for container in self.writers["worker"]
                            if self.status(container) == "running"), None)
            if running is None:
                raise ValueError("在线备份需要正常运行的 worker")
            transport = archive / ".snapshot.tar"
            with transport.open("wb") as output:
                run(["docker", "exec", running, "python", "-m", "app.infra.online_backup",
                     "stream", "/backups"], stdout=output)
            with tarfile.open(transport, "r:") as data:
                data.extractall(archive, filter="data")
            transport.unlink()
            verify_archive(archive, "compose")
            return "online"
        with self.offline():
            with (archive / "metadata.dump").open("wb") as dump:
                self.pg("pg_dump", "--format=custom", "--dbname", self.database, stdout=dump)
            run(self.volume_command("backup", archive, "-"), stdout=sys.stderr)
        return "pg_dump"

    def restore(self, archive, manifest):
        if manifest.get("metadata_kind") != "pg_dump":
            raise ValueError("PostgreSQL 归档类型无效")
        online = manifest["format"] == 3
        if online and (not self.has_worker or manifest.get("storage_backend") != self.storage_backend):
            raise ValueError("在线归档要求配置一致的四容器目标")
        inventory = self.worker_tool("object-preflight", archive).stdout.strip() if online else None
        key = uuid.uuid4().hex
        staging, previous = f"makb_next_{key}", f"makb_prev_{key}"
        maintenance = "--maintenance-db=template1"
        with self.offline() as stopped:
            if online:
                creation = self.worker_tool("create-database", archive, staging).stdout
                self.database_properties(creation, atomic=False)
            else:
                self.pg("createdb", maintenance, "--template=template0", staging)
            try:
                with (archive / "metadata.dump").open("rb") as dump:
                    self.pg("pg_restore", "--exit-on-error", "--single-transaction",
                            "--dbname", staging, stdin=dump)
                if online:
                    properties = self.worker_tool("restore-database-properties", archive, staging).stdout
                    self.database_properties(properties, atomic=True)
                    self.worker_tool("database-access", archive, staging)
                self.switch_volumes_and_database(archive, key, staging, previous, stopped, inventory)
            except RecoveryRequired:
                print(f"待核对数据库：{self.database}、{staging}、{previous}", file=sys.stderr)
                raise
            except BaseException:
                self.pg("dropdb", maintenance, "--if-exists", staging)
                raise
            try:
                self.pg("dropdb", maintenance, previous)
            except (OSError, subprocess.CalledProcessError) as error:
                print(f"警告：恢复已提交，旧数据库待清理：{previous}：{error}", file=sys.stderr)

    def worker_tool(self, action, archive, *values):
        # 主机归档保持私有权限。一次性工具以调用者的数字身份读取只读挂载。
        identity = ["--user", f"{os.geteuid()}:{os.getegid()}"] if os.name == "posix" else []
        return run([*self.compose, "run", "--rm", "--no-deps", "--pull", "never", *identity,
                    "--volume", f"{archive}:/archive:ro", "--entrypoint", "python", "worker",
                    "-m", "app.infra.online_backup", action, "/archive", *values],
                   stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def database_properties(self, sql, *, atomic):
        args = ["--single-transaction"] if atomic else []
        self.pg("psql", "-Xq", "--set=ON_ERROR_STOP=1", *args, "--dbname=template1", "--file=-",
                input=sql.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def replace_database(self, retained, incoming):
        sql = 'ALTER DATABASE :"live" RENAME TO :"retained";\nALTER DATABASE :"incoming" RENAME TO :"live";\n'
        self.pg("psql", "-X", "--quiet", "--single-transaction", "--set=ON_ERROR_STOP=1",
                "--dbname=template1", f"--set=live={self.database}", f"--set=retained={retained}",
                f"--set=incoming={incoming}", "--file=-", input=sql, text=True, stdout=sys.stderr)

    def verify_restored_services(self, stopped, archive, inventory):
        self.start_services("minio")
        if inventory is not None:
            self.worker_tool("restore-objects", archive, inventory)
        self.start_services("minio", "app")
        if self.has_worker and "worker" in stopped:
            self.start_services("worker")
        for service in self.writers:
            if service not in stopped:
                run([*self.compose, "stop", service], stdout=sys.stderr)
        # 新态已经过健康检查，离开维护窗口时无需再启动。
        stopped.clear()

    def switch_volumes_and_database(self, archive, key, staging, previous, stopped, inventory):
        variant = f"online-{self.storage_backend}" if inventory is not None else "legacy"
        with subprocess.Popen(self.volume_command("restore", archive, key, variant), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as worker:
            try:
                if worker.stdout.readline().strip() != "ready":
                    raise RecoveryRequired("无法确认数据卷恢复状态")
                restore_error = None
                health_failed = False
                try:
                    self.replace_database(previous, staging)
                except subprocess.CalledProcessError as error:
                    restore_error = error
                    # 仅在能确认事务未提交时回滚数据卷。
                    outcome = self.pg(
                        "psql", "-XAt", "--dbname=template1", "--set=ON_ERROR_STOP=1",
                        f"--set=staging={staging}", f"--set=previous={previous}", "--file=-",
                        input="SELECT datname FROM pg_database WHERE datname IN (:'staging', :'previous');\n",
                        text=True, capture_output=True,
                    ).stdout.split()
                    if outcome != [staging]:
                        raise RecoveryRequired("无法确认数据库切换状态")
                else:
                    try:
                        self.verify_restored_services(stopped, archive, inventory)
                    except (OSError, KeyboardInterrupt, subprocess.CalledProcessError) as error:
                        restore_error = error
                        health_failed = True
                        print(f"Compose 新态服务启动或健康检查失败，开始回滚：{error}", file=sys.stderr)
                        run([*self.compose, "stop", *self.writers], stdout=sys.stderr)
                        self.replace_database(staging, previous)
                decision = "rollback" if restore_error else "commit"
                worker.stdin.write(decision + "\n")
                worker.stdin.close()
                if worker.wait() != 0:
                    raise RecoveryRequired("数据卷操作未确认完成")
            except (OSError, KeyboardInterrupt, RecoveryRequired, subprocess.CalledProcessError) as error:
                raise RecoveryRequired(f"请检查数据卷恢复目录 .makb-restore-{key}：{error}") from error
            if health_failed:
                print("已回滚到恢复前的数据库与两个数据卷。", file=sys.stderr)
            if restore_error:
                raise restore_error


def main():
    action, directory, *args = sys.argv[1:]
    parser = argparse.ArgumentParser(
        description="全量备份或恢复 PostgreSQL、应用文件与对象存储。需要 Python 3.12+。",
        epilog="默认 BACKUP_MODE=compose，使用 deploy/.env（BACKUP_ENV_FILE 可覆盖），恢复期间暂停服务。"
               "离线演练用 BACKUP_MODE=local，停止全部写入后设置 BACKUP_METADATA_FILE、"
               "STORAGE_LOCAL_ROOT。包含旧版 DuckDB 时额外设置 DUCKDB_DATA_DIR。"
               "非 SQLite 文件设 BACKUP_METADATA_KIND=dump。"
               "备份输出目录可设 BACKUP_DIR，Compose 恢复需沿用部署配置和加密密钥。",
    )
    parser.add_argument("archive", type=Path, metavar="归档目录" if action == "restore" else "输出目录",
                        nargs=None if action == "restore" else "?")
    options = parser.parse_args(args)
    mode = os.environ.get("BACKUP_MODE", "compose")
    if mode not in COVERAGE:
        raise ValueError("BACKUP_MODE 仅支持 compose 或 local")
    path = options.archive or env_path("BACKUP_DIR", Path.home() / "makb-backups")
    if path.is_symlink() or path.is_junction():
        raise ValueError("备份路径不能是链接")
    path = path.resolve()
    # 校验必须早于 Compose 探测、停机或本机目标写入。
    manifest = verify_archive(path, mode) if action == "restore" else None
    state = LocalState() if mode == "local" else ComposeState(Path(directory))
    state.guard(path)
    if manifest is not None and isinstance(state, LocalState):
        state.metadata.parent.mkdir(parents=True, exist_ok=True)
    with operation_lock(state.lock):
        if manifest is not None:
            state.restore(path, manifest)
        else:
            path.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            final = path / f"backup-{now:%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
            with tempfile.TemporaryDirectory(prefix=".backup-", dir=path, ignore_cleanup_errors=False) as staging:
                archive = Path(staging)
                kind = state.backup(archive)
                if kind != "online":
                    coverage = COVERAGE[mode]
                    if isinstance(state, LocalState) and state.duckdb is None:
                        coverage = LOCAL_COVERAGE
                    manifest = {"format": 1, "mode": mode, "created_at": now.isoformat(),
                                "coverage": coverage, "metadata_kind": kind}
                    (archive / "manifest.json").write_text(
                        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
                    )
                    (archive / "SHA256SUMS").write_bytes(checksums(archive))
                verify_archive(archive, mode)
                archive.rename(final)
            path = final
    print(path)


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, interrupt)
try:
    main()
except subprocess.CalledProcessError as error:
    if error.stderr:
        print(error.stderr, file=sys.stderr)
    print(f"备份恢复命令失败，退出码 {error.returncode}。", file=sys.stderr)
    sys.exit(1)
except KeyError as error:
    print(f"备份恢复失败：部署配置或清单缺少 {error.args[0]}", file=sys.stderr)
    sys.exit(1)
except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
    print(f"备份恢复失败：{error}", file=sys.stderr)
    sys.exit(1)
except KeyboardInterrupt:
    print("备份恢复已中断。", file=sys.stderr)
    sys.exit(130)
