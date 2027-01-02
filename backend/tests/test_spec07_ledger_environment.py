"""三条台账取证入口的合成 Docker 边界，无真实守护进程、数据库或浏览器。"""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import spec07_ledger_chrome as chrome
from tests import spec07_ledger_environment as environment
from tests import spec07_ledger_tree as tree
from tests import spec07_production_actions as actions

BASE = "a" * 40
TREE = "b" * 40
IMAGE = "sha256:" + "c" * 64
PROJECT = "makb-07-synthetic"
NETWORK = f"{PROJECT}_default"
NETWORK_ID = "d" * 64
SERVICES = ("app", "worker", "postgres", "minio")
IDS = {name: str(i + 1) * 64 for i, name in enumerate(SERVICES)}
QUOTAS = ((1.25, 768), (3, 3584), (1.5, 1024), (.75, 512))
COMMANDS = (
    ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"],
    ["python", "-m", "app.worker"],
    ["postgres"],
    ["server", "/data"],
)
PG_PORT = "15432"
APP_PORT = "18080"
MOUNTS = {
    "app": [("app_data", "/data", True)],
    "worker": [("app_data", "/data", False), ("backup_data", "/backups", True)],
    "postgres": [("postgres_data", "/var/lib/postgresql/data", True)],
    "minio": [("minio_data", "/data", True)],
}
APP_ENV = [
    "DATABASE_URL=postgresql+psycopg://fixture:synthetic@postgres:5432/isolated",
    "STORAGE_BACKEND=minio", "MINIO_ENDPOINT=minio:9000", "MINIO_BUCKET=isolated", "MINIO_SECURE=false",
    "MAKB_EXTERNAL_EVIDENCE_ORIGINS=https://wire07.invalid:17407",
]
PROJECT_LABEL = "com.docker.compose.project"
RUN_LABEL = "makb.ledger.run"
OLD_RUN = "f" * 32


def projected_inspect(container: dict[str, Any], template: str) -> str:
    """按正式 Go 模板的服务分支模拟源端选择，仅处理合成容器。"""
    config = container["Config"]
    labels = config["Labels"]
    service = labels["com.docker.compose.service"]
    branches = re.findall(
        r'if eq \$service ((?:\s*"[^"]+")+)\s*}}\s*{{-?\s*'
        r'if eq \$key ((?:\s*"[^"]+")+)\s*}}',
        template,
    )
    keys = {
        key for services, fields in branches if service in re.findall(r'"([^"]+)"', services)
        for key in re.findall(r'"([^"]+)"', fields)
    }
    # 模板内嵌的项目和运行标识须与当前合成容器标签一致才取环境。
    labels_match = all(json.dumps(labels.get(label)) in template for label in (PROJECT_LABEL, RUN_LABEL))
    values = [entry for entry in config["Env"] if entry.partition("=")[0].upper() in keys] if labels_match else []
    selected = {
        "Labels": {label: labels.get(label) for label in (PROJECT_LABEL, "com.docker.compose.service", RUN_LABEL)},
        "Cmd": config["Cmd"],
        "Hostname": config["Hostname"],
        "Env": values,
    }
    return json.dumps([{**container, "Config": selected}])


class SyntheticStack:
    def __init__(self) -> None:
        self.worktrees = ""
        self.project_members = list(IDS.values())
        self.volume_users: dict[str, list[str]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}
        self.containers: dict[str, dict[str, Any]] = {}
        for index, service in enumerate(SERVICES):
            mounts = []
            for key, destination, rw in MOUNTS[service]:
                name = f"{PROJECT}_{key}"
                source = f"/var/lib/docker/volumes/{name}/_data"
                self.volumes[name] = {
                    "Name": name, "Mountpoint": source, "Driver": "local", "Scope": "local", "Options": None,
                    "Labels": {PROJECT_LABEL: PROJECT, "com.docker.compose.volume": key},
                }
                self.volume_users.setdefault(name, []).append(IDS[service])
                mounts.append({"Type": "volume", "Driver": "local", "Name": name, "RW": rw,
                               "Destination": destination, "Source": source})
            port = {"app": ("8000/tcp", APP_PORT), "postgres": ("5432/tcp", PG_PORT)}.get(service)
            bindings = {} if port is None else {port[0]: [{"HostIp": "127.0.0.1", "HostPort": port[1]}]}
            env = {
                "postgres": ["PGDATA=/var/lib/postgresql/data", "POSTGRES_DB=isolated",
                             "POSTGRES_USER=fixture", "PG_MAJOR=16"],
                "minio": ["MINIO_ROOT_USER=fixture", "MINIO_ROOT_PASSWORD=synthetic"],
            }.get(service, APP_ENV)
            cpus, memory = QUOTAS[index]
            self.containers[service] = {
                "Id": IDS[service], "Image": IMAGE if index < 2 else "sha256:" + str(index) * 64,
                "Path": COMMANDS[index][0], "Args": COMMANDS[index][1:],
                "State": {"Running": True, "Health": {"Status": "healthy"}}, "RestartCount": 0,
                "HostConfig": {"NanoCpus": int(cpus * 10**9), "Memory": memory * 1024**2, "NetworkMode": NETWORK},
                "Config": {"Labels": {PROJECT_LABEL: PROJECT, "com.docker.compose.service": service},
                           "Env": list(env), "Cmd": COMMANDS[index], "Hostname": IDS[service][:12]},
                "NetworkSettings": {"Ports": bindings, "Networks": {
                    NETWORK: {"NetworkID": NETWORK_ID, "Aliases": [service], "IPAddress": f"172.24.0.{index + 2}"}
                }},
                "Mounts": mounts,
            }
        self.network: dict[str, Any] = {
            "Name": NETWORK, "Id": NETWORK_ID, "Driver": "bridge", "Scope": "local",
            "Labels": {PROJECT_LABEL: PROJECT, "com.docker.compose.network": "default"},
            "Containers": {IDS[service]: {"IPv4Address": f"172.24.0.{i + 2}/16"}
                           for i, service in enumerate(SERVICES)},
        }
        self.lab_requests = 0
        self.engine_id = "synthetic-desktop-linux"
        self.namespace: dict[str, tuple[list[str], list[str]]] = {}

    def command(self, args: Any, *pos: Any, **kwargs: Any) -> str:
        command = tuple(args)
        if command[0] == "git":
            return {
                ("worktree", "list", "--porcelain", "-z"): self.worktrees,
                ("rev-parse", "HEAD"): BASE,
                ("rev-parse", "--show-toplevel"): str(Path(tree.__file__).resolve().parents[2]),
                ("cat-file", "-t", TREE): "tree",
            }.get(command[1:], "")
        assert command[0] == "docker"
        args = command[1:]
        if args[0] == "context":
            return "desktop-linux" if args[1] == "show" else "npipe:////./pipe/dockerDesktopLinuxEngine"
        if args[0] == "info":
            return self.engine_id
        if args[:2] in {("ps", "-a"), ("volume", "ls"), ("network", "ls")}:
            names, labelled = self.namespace.get(args[0], ([], []))
            return "\n".join(labelled if "--filter" in args else names)
        if args[:2] == ("image", "inspect"):
            return TREE if "makb.ledger.tree" in args[3] else BASE
        if args[:2] == ("volume", "inspect"):
            return json.dumps([self.volumes[args[-1]]])
        if args[:2] == ("network", "inspect"):
            return json.dumps([self.network])
        if args[0] == "ps":
            if args[-1].startswith("volume="):
                return "\n".join(self.volume_users[args[-1].split("=", 1)[1]])
            if args[-1].startswith("label=com.docker.compose.service="):
                return IDS[args[-1].split("=", 2)[-1]]
            return "\n".join(self.project_members)
        service, = (name for name, cid in IDS.items() if cid == args[-1] or cid == args[1])
        container = self.containers[service]
        if args[0] == "port":
            port = APP_PORT if service == "app" else PG_PORT
            return f"127.0.0.1:{port}"
        assert args[0] == "inspect"
        if "--format" not in args:
            return json.dumps([container])
        if args[1:3] == ("--type=container", "--format"):
            return projected_inspect(container, args[3])
        if "Mounts" in args[2]:
            return "\n".join(mount["Destination"] for mount in container["Mounts"])
        host = container["HostConfig"]
        return f"{container['Image']} true 0 {host['NanoCpus']} {host['Memory']}"

    def getfixturevalue(self, key: str) -> Any:
        assert key == "lab"
        self.lab_requests += 1
        pytest.fail("合成栈已到达生产夹具断点", pytrace=False)


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SyntheticStack:
    fixture = SyntheticStack()
    fixture.worktrees = f"worktree {tmp_path / 'original'}\0HEAD {BASE}\0\0"
    monkeypatch.setattr(chrome.subprocess, "check_output", fixture.command)
    monkeypatch.setattr(chrome.shutil, "which", lambda _: "synthetic-node")
    root = Path(tree.__file__).resolve().parents[2]
    executable = (tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
                  if sys.platform == "win32" else tmp_path / "google-chrome")
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    (tmp_path / "wire.bearer").write_text("synthetic", encoding="ascii")
    for name, value in {
        "MODE": "sample", "URL": f"http://127.0.0.1:{APP_PORT}",
        "OBSERVER": f"postgresql+psycopg://fixture:synthetic@127.0.0.1:{PG_PORT}/isolated",
        "FDE": "fixture-admin", "INITIAL": "synthetic", "OPERATOR": "synthetic",
        "EDGE": str(tmp_path), "CHROME": str(executable), "PLAYWRIGHT": str(tmp_path),
        "ARTIFACTS": str(tmp_path / "evidence"), "LEDGER_PROJECT": PROJECT, "LEDGER_IMAGE": IMAGE,
        "LEDGER_MANIFEST": str(tmp_path / "manifest"),
    }.items():
        monkeypatch.setenv(f"MAKB_07_{name}", value)
    monkeypatch.setenv("GIT_WORK_TREE", str(root))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "candidate.index"))
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "PGHOSTADDR", "PGSERVICE", "PGOPTIONS"):
        monkeypatch.delenv(name, raising=False)
    return fixture


def prepare(mode: str, monkeypatch: pytest.MonkeyPatch) -> str:
    for name in ("SHA", "BASE", "TREE", "RUN"):
        monkeypatch.delenv(f"MAKB_07_LEDGER_{name}", raising=False)
    if mode in {"tree", "http-tree"}:
        monkeypatch.setenv("MAKB_07_LEDGER_BASE", BASE)
        monkeypatch.setenv("MAKB_07_LEDGER_TREE", TREE)
    else:
        monkeypatch.setenv("MAKB_07_LEDGER_SHA", BASE)
    return environment.prepare_stack()


def label_created_stack(stack: SyntheticStack, run: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKB_07_LEDGER_RUN", run)
    stack.network["Labels"][RUN_LABEL] = run
    for item in stack.containers.values():
        item["Config"]["Labels"][RUN_LABEL] = run
        item["State"] = {"Status": "created", "Running": False}
    for volume in stack.volumes.values():
        volume["Labels"][RUN_LABEL] = run
        # Docker Desktop 的 Linux VM 时钟不作为宿主时钟的比较依据。
        volume["CreatedAt"] = "2024-08-10T01:02:03-07:00"


@pytest.fixture
def registered(stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    mode = request.getfixturevalue("mode") if "mode" in request.fixturenames else "http"
    label_created_stack(stack, prepare(mode, monkeypatch), monkeypatch)
    environment.seal_stack()
    for item in stack.containers.values():
        item["State"] = {"Status": "running", "Running": True, "Health": {"Status": "healthy"}}


def run_entry(mode: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch) -> None:
    if mode in {"http", "http-tree"}:
        actions.test_external_ledger_pages(stack)  # pyright: ignore[reportArgumentType]
    elif mode == "formal":
        chrome.test_external_ledger_chrome_preflight(stack, monkeypatch)  # pyright: ignore[reportArgumentType]
    else:
        tree.test_tree_preflight(stack, monkeypatch)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("mode", ["tree", "formal", "http", "http-tree"])
@pytest.mark.usefixtures("registered")
def test_isolated_stack_reaches_lab(mode: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(pytest.fail.Exception, match="合成栈已到达生产夹具断点"):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 1


@pytest.mark.parametrize("relation", ["original", "parent", "child", "shared-index", "missing"])
@pytest.mark.parametrize("mode", ["tree"])
@pytest.mark.usefixtures("registered")
def test_tree_rejects_overlapping_checkout(
    relation: str, mode: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(tree.__file__).resolve().parents[2]
    if relation == "missing":
        stack.worktrees = ""
    elif relation == "shared-index":
        monkeypatch.setenv("GIT_INDEX_FILE", str(root / "candidate.index"))
    else:
        checkout = {"original": root, "parent": root.parent, "child": root / "sub"}[relation]
        stack.worktrees += f"worktree {checkout}\0HEAD {BASE}\0\0"
    with pytest.raises(pytest.fail.Exception, match="工作树|独立索引"):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 0


@pytest.mark.parametrize("mode", ["tree", "formal"])
@pytest.mark.parametrize(("field", "message"), [
    ("old-pg-volume", "postgres.*挂载"),
    ("old-minio-volume", "minio.*挂载"),
    ("app-bind-mount", "app.*挂载"),
    ("worker-volume-source", "worker.*挂载"),
    ("foreign-volume-user", "卷.*独占"),
    ("foreign-volume-label", "卷.*归属"),
    ("bind-backed-volume", "卷.*归属"),
    ("additional-project-container", "项目.*四服务"),
    ("wrong-app-database", "app.*数据库"),
    ("wrong-worker-host", "worker.*数据库"),
    ("wrong-app-minio", "app.*MinIO"),
    ("wrong-worker-minio", "worker.*MinIO"),
    ("wrong-observer-database", "观察者.*数据库"),
    ("wrong-observer-port", "postgres.*回环"),
    ("observer-hostaddr-query", "观察者.*数据库"),
    ("observer-libpq-hostaddr", "观察者.*数据库"),
    ("worker-replaced", "worker.*进程"),
    ("app-entrypoint", "app.*入口进程"),
    ("unapproved-edge", "worker.*HTTPS"),
    ("remote-docker", "本机 Docker"),
    ("foreign-network-container", "网络.*独占"),
    ("minio-alias-collision", "网络.*别名"),
])
@pytest.mark.usefixtures("registered")
def test_rejects_unisolated_stack_before_lab(
    mode: str, field: str, message: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, worker, postgres, minio = (stack.containers[name] for name in SERVICES)
    if field == "old-pg-volume":
        postgres["Mounts"][0]["Name"] = "deployed_postgres_data"
    elif field == "old-minio-volume":
        minio["Mounts"][0]["Name"] = "deployed_minio_data"
    elif field == "app-bind-mount":
        app["Mounts"][0]["Type"] = "bind"
    elif field == "worker-volume-source":
        worker["Mounts"][0]["Source"] = "/deployed/volume"
    elif field == "foreign-volume-user":
        stack.volume_users[f"{PROJECT}_backup_data"].append("a" * 64)
    elif field == "foreign-volume-label":
        stack.volumes[f"{PROJECT}_minio_data"]["Labels"][PROJECT_LABEL] = "deployed"
    elif field == "bind-backed-volume":
        stack.volumes[f"{PROJECT}_postgres_data"]["Options"] = {"type": "none", "device": "/deployed"}
    elif field == "additional-project-container":
        stack.project_members.append("a" * 64)
    elif field == "wrong-app-database":
        app["Config"]["Env"][0] = "DATABASE_URL=postgresql+psycopg://fixture@postgres:5432/deployed"
    elif field == "wrong-worker-host":
        worker["Config"]["Env"][0] = "DATABASE_URL=postgresql+psycopg://fixture@other-db:5432/isolated"
    elif field == "wrong-app-minio":
        app["Config"]["Env"][2] = "MINIO_ENDPOINT=other-minio:9000"
    elif field == "wrong-worker-minio":
        worker["Config"]["Env"][2] = "MINIO_ENDPOINT=minio:9999"
    elif field == "wrong-observer-database":
        monkeypatch.setenv("MAKB_07_OBSERVER", f"postgresql+psycopg://fixture@127.0.0.1:{PG_PORT}/deployed")
    elif field == "wrong-observer-port":
        monkeypatch.setenv("MAKB_07_OBSERVER", "postgresql+psycopg://fixture@127.0.0.1:5432/isolated")
    elif field == "observer-hostaddr-query":
        monkeypatch.setenv(
            "MAKB_07_OBSERVER", f"postgresql+psycopg://fixture@127.0.0.1:{PG_PORT}/isolated?hostaddr=192.0.2.10",
        )
    elif field == "observer-libpq-hostaddr":
        monkeypatch.setenv("PGHOSTADDR", "192.0.2.10")
    elif field == "worker-replaced":
        worker["Config"]["Cmd"] = ["python", "-c", "pass"]
    elif field == "app-entrypoint":
        app["Path"] = "/unexpected-wrapper"
    elif field == "unapproved-edge":
        worker["Config"]["Env"].pop()
    elif field == "remote-docker":
        monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.10:2376")
    elif field == "foreign-network-container":
        stack.network["Containers"]["a" * 64] = {"IPv4Address": "172.24.0.9/16"}
    elif field == "minio-alias-collision":
        worker["NetworkSettings"]["Networks"][NETWORK]["Aliases"].append("minio")
    with pytest.raises(pytest.fail.Exception, match=message):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 0

@pytest.mark.parametrize("mode", ["tree", "formal"])
@pytest.mark.parametrize(("name", "message"), [
    ("node", "需要 Node"),
    ("observer", "缺少正式配置 MAKB_07_OBSERVER"),
    ("edge-file", "edge-material"),
])
@pytest.mark.usefixtures("registered")
def test_formal_dependencies_fail_before_lab(
    mode: str, name: str, message: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    if name == "node":
        monkeypatch.setattr(chrome.shutil, "which", lambda _: None)
    elif name == "observer":
        monkeypatch.delenv("MAKB_07_OBSERVER")
    else:
        (tmp_path / "wire.bearer").unlink()
    with pytest.raises(pytest.fail.Exception, match=message):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 0

@pytest.mark.parametrize("mode", ["tree", "formal", "http", "http-tree"])
@pytest.mark.parametrize("name", ["app_data", "backup_data", "postgres_data", "minio_data"])
@pytest.mark.usefixtures("registered")
def test_same_project_old_volume_stops_before_lab(
    mode: str, name: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 保留正确的名字、路径、Compose 项目标签和独占挂载，只改变本轮身份。
    old = stack.volumes[f"{PROJECT}_{name}"]
    old["Labels"][RUN_LABEL] = OLD_RUN
    old["CreatedAt"] = "2025-01-01T00:00:00Z"
    with pytest.raises(pytest.fail.Exception, match="卷.*运行标识"):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 0


@pytest.mark.parametrize("mode", ["tree", "formal", "http", "http-tree"])
@pytest.mark.usefixtures("registered")
def test_wrong_run_container_stops_before_lab(
    mode: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack.containers["worker"]["Config"]["Labels"][RUN_LABEL] = OLD_RUN
    with pytest.raises(pytest.fail.Exception, match="worker.*运行标识"):
        run_entry(mode, stack, monkeypatch)
    assert stack.lab_requests == 0


@pytest.mark.usefixtures("registered")
def test_http_rejects_wrong_loopback_before_lab(stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKB_07_URL", "http://127.0.0.1:19081")
    with pytest.raises(pytest.fail.Exception, match="app.*回环"):
        run_entry("http", stack, monkeypatch)
    assert stack.lab_requests == 0

@pytest.mark.parametrize(("kind", "name", "labelled"), [
    ("volume", f"{PROJECT}_postgres_data", False),
    ("volume", f"{PROJECT}_minio_data", False),
    ("volume", f"{PROJECT}_app_data", False),
    ("volume", f"{PROJECT}_backup_data", False),
    ("network", NETWORK, False),
    ("ps", f"{PROJECT}-app-1", False),
    ("ps", "renamed-exited-container", True),
    ("volume", "renamed-volume", True),
    ("network", "renamed-network", True),
])
def test_prepare_refuses_occupied_namespace(
    kind: str, name: str, labelled: bool, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    stack.namespace[kind] = ([name], [name] if labelled else [])
    with pytest.raises(environment.IsolationError, match="命名空间已有"):
        prepare("formal", monkeypatch)
    assert not (tmp_path / "manifest").exists()


def test_prepare_issues_distinct_ids_in_fresh_directories(
    stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    first = prepare("formal", monkeypatch)
    monkeypatch.setenv("MAKB_07_LEDGER_MANIFEST", str(tmp_path / "manifest2"))
    assert prepare("formal", monkeypatch) != first
    assert stack.lab_requests == 0


def test_seal_refuses_running_stack_and_existing_manifest(
    stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    label_created_stack(stack, prepare("formal", monkeypatch), monkeypatch)
    item = stack.containers["app"]
    item["State"]["Status"] = "running"
    with pytest.raises(environment.IsolationError, match="首次启动前"):
        environment.seal_stack()
    assert not (tmp_path / "manifest" / "resources.json").exists()
    item["State"]["Status"] = "created"
    environment.seal_stack()
    with pytest.raises(FileExistsError):
        environment.seal_stack()


@pytest.mark.usefixtures("registered")
@pytest.mark.parametrize("changed", ["engine", "network", "resource", "volume", "missing"])
def test_http_requires_exact_sealed_identity(
    changed: str, stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    match = "封存清单"
    if changed == "engine":
        stack.engine_id = "different-engine"
        match = "引擎"
    elif changed == "network":
        stack.network["Labels"][RUN_LABEL] = OLD_RUN
        match = "网络运行标识"
    elif changed == "resource":
        stack.containers["postgres"]["Image"] = "sha256:" + "e" * 64
    elif changed == "volume":
        stack.volumes[f"{PROJECT}_postgres_data"]["CreatedAt"] = "2027-01-02T03:04:05Z"
    else:
        (tmp_path / "manifest" / "resources.json").unlink()
        match = "resources.json"
    with pytest.raises(pytest.fail.Exception, match=match):
        run_entry("http", stack, monkeypatch)
    assert stack.lab_requests == 0


def test_same_sealed_stack_can_enter_preflight_formal_and_http(
    stack: SyntheticStack, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    label_created_stack(stack, prepare("formal", monkeypatch), monkeypatch)
    environment.seal_stack()
    for item in stack.containers.values():
        item["State"] = {"Status": "running", "Running": True, "Health": {"Status": "healthy"}}
    for entry in (chrome.test_external_ledger_chrome_preflight, chrome.test_external_ledger_chrome_pages):
        with pytest.raises(pytest.fail.Exception, match="合成栈已到达生产夹具断点"):
            entry(stack, monkeypatch)  # pyright: ignore[reportArgumentType]
    before, formal = (
        json.loads((tmp_path / "evidence" / folder / "before.json").read_text(encoding="utf-8"))
        for folder in ("ledger-chrome-preflight", "ledger-chrome-formal")
    )
    with pytest.raises(pytest.fail.Exception, match="合成栈已到达生产夹具断点"):
        run_entry("http", stack, monkeypatch)
    http = json.loads((tmp_path / "evidence" / "ledger-http-isolation.json").read_text(encoding="utf-8"))
    assert before == formal == {"commit": BASE, **http}
    assert stack.lab_requests == 3
