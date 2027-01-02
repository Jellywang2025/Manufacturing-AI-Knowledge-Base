"""Spec-07 台账三入口共用的四服务隔离检查，只读 Docker 元数据。"""

import argparse
import json
import os
import re
import secrets
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

ROOT = Path(__file__).resolve().parents[2]
PROJECT_LABEL = "com.docker.compose.project"
RUN_LABEL = "makb.ledger.run"
ORIGIN = "https://wire07.invalid:17407"
PG_DATA = "/var/lib/postgresql/data"
LIMITS = {"app": (1.25, 768), "worker": (3, 3584), "postgres": (1.5, 1024), "minio": (.75, 512)}
COMMANDS = {
    "app": ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"],
    "worker": ["python", "-m", "app.worker"],
    "postgres": ["postgres"],
    "minio": ["server", "/data"],
}
MOUNTS = {
    "app": (("/data", "app_data", True),),
    "worker": (("/data", "app_data", False), ("/backups", "backup_data", True)),
    "postgres": ((PG_DATA, "postgres_data", True),),
    "minio": (("/data", "minio_data", True),),
}
PG_REDIRECT = {"PGHOSTADDR", "PGSERVICE", "PGOPTIONS"}
VOLUME_KEYS = sorted({key for mounts in MOUNTS.values() for _, key, _ in mounts})
RevisionKind = Literal["tree", "commit"]

# Docker CLI 在输出前核对运行标签并按服务选字段。不能把完整 Config、环境、
# 健康检查日志或无关标签传回测试进程。保留列表而非字典，以便拒绝同名配置。
CONTAINER_FIELDS = """
{{ $service := index .Config.Labels "com.docker.compose.service" }}
{{ $project := index .Config.Labels "com.docker.compose.project" }}
{{ $run := index .Config.Labels "makb.ledger.run" }}
[{"Id":{{ json .Id }},"Image":{{ json .Image }},"RestartCount":{{ json .RestartCount }},
"Path":{{ json .Path }},"Args":{{ json .Args }},"Mounts":{{ json .Mounts }},
"State":{"Running":{{ json .State.Running }},"Status":{{ json .State.Status }},
         "Health":{ {{ with index .State "Health" }}"Status":{{ json .Status }}{{ end }} }},
"HostConfig":{"NanoCpus":{{ json .HostConfig.NanoCpus }},"Memory":{{ json .HostConfig.Memory }},
    "NetworkMode":{{ json .HostConfig.NetworkMode }},"ExtraHosts":{{ json (index .HostConfig "ExtraHosts") }},
    "Dns":{{ json (index .HostConfig "Dns") }},"DnsSearch":{{ json (index .HostConfig "DnsSearch") }},
    "DnsOptions":{{ json (index .HostConfig "DnsOptions") }},"VolumesFrom":{{ json (index .HostConfig "VolumesFrom") }},
    "Tmpfs":{{ json (index .HostConfig "Tmpfs") }} },
"NetworkSettings":{"Networks":{{ json .NetworkSettings.Networks }},"Ports":{{ json .NetworkSettings.Ports }} },
"Config":{"Labels":{"com.docker.compose.project":{{ json $project }},
                    "com.docker.compose.service":{{ json $service }},"makb.ledger.run":{{ json $run }} },
          "Cmd":{{ json .Config.Cmd }},"Hostname":{{ json .Config.Hostname }},
"Env":[
{{ if and (eq $project PROJECT_VALUE) (eq $run RUN_VALUE) (ne $service "minio") }}
  {{ $sep := "" }}
  {{ range .Config.Env }}
    {{ $key := upper (index (split . "=") 0) }}
    {{ if eq $service "app" "worker" }}
      {{ if eq $key "DATABASE_URL" "STORAGE_BACKEND" "MINIO_ENDPOINT" "MINIO_BUCKET" "MINIO_SECURE" "MAKB_EXTERNAL_EVIDENCE_ORIGINS" "PGHOSTADDR" "PGSERVICE" "PGOPTIONS" }}
        {{ $sep }}{{ json . }}{{ $sep = "," }}
      {{ end }}
    {{ else if eq $service "postgres" }}
      {{ if eq $key "PG_MAJOR" "PGDATA" "POSTGRES_DB" "POSTGRES_INITDB_WALDIR" }}
        {{ $sep }}{{ json . }}{{ $sep = "," }}
      {{ end }}
    {{ end }}
  {{ end }}
{{ end }}
]}}]
"""


class IsolationError(RuntimeError):
    """只携带静态诊断，禁止将容器环境、连接串或 Docker 输出写进异常。"""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise IsolationError(message)


def _docker(*args: str) -> str:
    return subprocess.check_output(("docker", *args), cwd=ROOT, text=True,
                                   encoding="utf-8", stderr=subprocess.DEVNULL, timeout=20).strip()


def _inspect(*args: str) -> dict[str, Any]:
    rows = json.loads(_docker(*args))
    _require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict), "Docker inspect 元数据不完整")
    return rows[0]


def _local_engine() -> dict[str, str]:
    endpoint = os.environ.get("DOCKER_HOST", "") if not os.environ.get("DOCKER_CONTEXT") else ""
    if not endpoint:
        context = _docker("context", "show")
        endpoint = _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}", context)
    _require(endpoint.startswith(("unix:///", "npipe:////./pipe/")), "隔离取证要求本机 Docker 引擎")
    engine_id = _docker("info", "--format", "{{.ID}}")
    _require(re.fullmatch(r"[a-zA-Z0-9:_-]+", engine_id), "无法确认本机 Docker 引擎身份")
    return {"endpoint": endpoint, "id": engine_id}


def _container_environment(container: dict[str, Any], service: str) -> dict[str, str]:
    entries = container["Config"]["Env"]
    environment = {}
    for entry in entries:
        name, delimiter, value = entry.partition("=")
        name = name.upper()
        _require(delimiter and name and name not in environment, f"{service} 容器环境缺失或含重复配置")
        environment[name] = value
    return environment


def _pg_url(value: str, environment: Mapping[str, str], message: str) -> URL:
    try:
        url = make_url(value)
        _require(url.drivername == "postgresql+psycopg" and url.username and url.database and url.port
                 and not url.query and not any(environment.get(name) for name in PG_REDIRECT), message)
    except (ArgumentError, ValueError):
        raise IsolationError(message) from None
    return url


def _check_targets(containers: dict[str, dict[str, Any]], observer: URL) -> None:
    postgres = _container_environment(containers["postgres"], "postgres")
    database = postgres.get("POSTGRES_DB")
    _require(postgres.get("PG_MAJOR") == "16" and postgres.get("PGDATA") == PG_DATA
             and not postgres.get("POSTGRES_INITDB_WALDIR") and database, "postgres 数据库与 PG16 数据目录不可核实")
    _require(observer.database == database, "观察者数据库与隔离 postgres 不一致")
    buckets = set()
    for service in ("app", "worker"):
        env = _container_environment(containers[service], service)
        trusted = {entry.strip() for entry in env.get("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "").split(",")}
        _require(ORIGIN in trusted, f"{service} 缺少受控 HTTPS 原点授权")
        reason = f"{service} 数据库必须指向隔离 postgres"
        url = _pg_url(env.get("DATABASE_URL", ""), env, reason)
        _require((url.host, url.port, url.database) == ("postgres", 5432, database), reason)
        _require(env.get("STORAGE_BACKEND") == "minio" and env.get("MINIO_ENDPOINT") == "minio:9000"
                 and env.get("MINIO_SECURE", "").lower() == "false" and env.get("MINIO_BUCKET"),
                 f"{service} MinIO 必须指向隔离服务和已配置的桶")
        buckets.add(env["MINIO_BUCKET"])
    _require(len(buckets) == 1, "app 与 worker 的 MinIO 桶不一致")


def _check_network(network: dict[str, Any], containers: dict[str, dict[str, Any]]) -> None:
    name = network["Name"]
    endpoints = network["Containers"]
    _require(set(endpoints) == {item["Id"] for item in containers.values()}, "隔离网络必须由四服务独占")
    for service, container in containers.items():
        host = container["HostConfig"]
        networks = container["NetworkSettings"]["Networks"]
        _require(set(networks) == {name} and host["NetworkMode"] in {name, network["Id"]},
                 f"{service} 未独占隔离网络")
        ep = networks[name]
        ip = ep["IPAddress"]
        _require(ep["NetworkID"] == network["Id"] and ip
                 and endpoints[container["Id"]]["IPv4Address"].split("/")[0] == ip,
                 f"{service} 网络地址不可核实")
        aliases = set(ep.get("Aliases") or []) | set(ep.get("DNSNames") or []) | {container["Config"]["Hostname"]}
        _require({alias.lower().rstrip(".") for alias in aliases} & LIMITS.keys() == {service},
                 f"{service} 网络服务别名冲突或缺失")
        extra_hosts = host.get("ExtraHosts") or []
        _require(all(re.split(r"[:=]", entry, maxsplit=1)[0].lower().rstrip(".") not in LIMITS
                     for entry in extra_hosts) and not any(host.get(key) for key in ("Dns", "DnsSearch", "DnsOptions")),
                 f"{service} 网络名称解析存在覆盖")


def _check_volumes(project: str, containers: dict[str, dict[str, Any]], volumes: dict[str, Any]) -> None:
    users: dict[str, set[str]] = {key: set() for key in volumes}
    for service, container in containers.items():
        actual = {mount["Destination"]: mount for mount in container["Mounts"]}
        expected = MOUNTS[service]
        host = container["HostConfig"]
        _require(len(container["Mounts"]) == len(expected) and set(actual) == {mount[0] for mount in expected}
                 and not (host.get("VolumesFrom") or host.get("Tmpfs")), f"{service} 挂载与生产拓扑不符")
        for destination, key, writable in expected:
            mount = actual[destination]
            name = f"{project}_{key}"
            _require(mount["Type"] == "volume" and mount["Driver"] == "local" and mount["Name"] == name
                     and mount["RW"] is writable and mount["Source"], f"{service} 挂载未使用本次隔离卷")
            _require(volumes[key]["Mountpoint"] == mount["Source"], f"{service} 挂载的真实来源与隔离卷不符")
            users[key].add(container["Id"])
    _require(len({volume["Mountpoint"] for volume in volumes.values()}) == len(volumes), "隔离卷的实际来源重复")
    for key, expected_users in users.items():
        members = _docker("ps", "-aq", "--no-trunc", "--filter", f"volume={project}_{key}").splitlines()
        _require(set(members) == expected_users, "隔离卷应由预期服务独占")


def _check_port(container: dict[str, Any], service: str, internal: str, port: int) -> None:
    published = {key: bindings for key, bindings in (container["NetworkSettings"]["Ports"] or {}).items() if bindings}
    _require(published == {internal: [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
             and _docker("port", container["Id"], internal) == f"127.0.0.1:{port}",
             f"{service} 端口须独占绑定验收回环地址")


def ledger_candidate() -> tuple[RevisionKind, str]:
    tree = os.environ.get("MAKB_07_LEDGER_TREE", "")
    commit = os.environ.get("MAKB_07_LEDGER_SHA", "")
    if re.fullmatch(r"[a-f0-9]{40}", tree) and not commit:
        return "tree", tree
    if not tree and not os.environ.get("MAKB_07_LEDGER_BASE") and re.fullmatch(r"[a-f0-9]{40}", commit):
        return "commit", commit
    raise IsolationError("台账验收须指定唯一的候选树或固定提交")


def _launch_config(kind: RevisionKind, revision: str) -> dict[str, Any]:
    image = os.environ.get("MAKB_07_LEDGER_IMAGE", "")
    project = os.environ.get("MAKB_07_LEDGER_PROJECT", "")
    _require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "需提供固定 MAKB_07_LEDGER_IMAGE 镜像 ID")
    _require(re.fullmatch(r"makb-07-[a-z0-9-]+", project) and project != "makb-07-candidate",
             "MAKB_07_LEDGER_PROJECT 须指定本次独占 Compose 项目")
    engine = _local_engine()
    label = "makb.ledger.tree" if kind == "tree" else "org.opencontainers.image.revision"
    _require(_docker("image", "inspect", "--format", '{{index .Config.Labels "' + label + '"}}', image) == revision,
             "镜像缺少匹配的候选版本标签")
    return {"engine": engine, "project": project, "image": image, "kind": kind, "revision": revision}


def _record_dir() -> Path:
    value = os.environ.get("MAKB_07_LEDGER_MANIFEST", "")
    path = Path(value)
    _require(path.is_absolute() and not path.resolve().is_relative_to(ROOT),
             "MAKB_07_LEDGER_MANIFEST 须为仓外运行清单目录的绝对路径")
    return path


def _read_record(name: str) -> dict[str, Any]:
    try:
        result = json.loads((_record_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise IsolationError(f"缺少可读的本轮隔离清单 {name}") from None
    _require(isinstance(result, dict), "本轮隔离清单格式无效")
    return result


def _write_record(path: Path, facts: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8") as output:
        json.dump(facts, output, indent=2)


def prepare_stack() -> str:
    """创建 Compose 资源前只读核空，在仓外生成本轮标识和准备清单。"""
    config = _launch_config(*ledger_candidate())
    project = config["project"]
    for cmd, column in ((("ps", "-a"), "Names"), (("volume", "ls"), "Name"), (("network", "ls"), "Name")):
        names = _docker(*cmd, "--format", "{{." + column + "}}").splitlines()
        labelled = _docker(*cmd, "--filter", f"label={PROJECT_LABEL}={project}", "--format", "{{." + column + "}}")
        _require(not labelled and not any(name == project or name.startswith((project + "_", project + "-"))
                                          for name in names), "隔离项目命名空间已有容器、卷或网络")
    run = secrets.token_hex(16)
    folder = _record_dir()
    folder.mkdir(parents=True, exist_ok=False)
    _write_record(folder / "prepared.json", {**config, "run": run})
    return run


def _prepared(config: dict[str, Any]) -> dict[str, Any]:
    recorded = _read_record("prepared.json")
    run = os.environ.get("MAKB_07_LEDGER_RUN", "")
    _require(re.fullmatch(r"[a-f0-9]{32}", run) and recorded == {**config, "run": run},
             "本轮运行标识、引擎、项目或候选与创建前清单不一致")
    return recorded


def _discover(project: str, run: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    ids = _docker("ps", "-aq", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}").splitlines()
    _require(len(ids) == len(LIMITS) and len(set(ids)) == len(ids)
             and all(re.fullmatch(r"[a-f0-9]{64}", item) for item in ids), "隔离项目必须恰有四服务")
    containers = {}
    projection = CONTAINER_FIELDS.replace("PROJECT_VALUE", json.dumps(project)).replace("RUN_VALUE", json.dumps(run))
    for cid in ids:
        item = _inspect("inspect", "--type=container", "--format", projection, cid)
        labels = item["Config"]["Labels"]
        service = labels.get("com.docker.compose.service")
        _require(labels.get(PROJECT_LABEL) == project and service in LIMITS
                 and service not in containers and item["Id"] == cid, "隔离项目的四服务身份不符")
        _require(labels.get(RUN_LABEL) == run, f"{service} 的运行标识与本轮不符")
        containers[service] = item

    name = f"{project}_default"
    network = _inspect("network", "inspect", name)
    labels = network["Labels"]
    _require(network["Name"] == name and network["Driver"] == "bridge" and network["Scope"] == "local"
             and labels.get(PROJECT_LABEL) == project and labels.get("com.docker.compose.network") == "default",
             "隔离网络归属不明")
    _require(labels.get(RUN_LABEL) == run, "隔离网络运行标识与本轮不符")

    volumes = {}
    for key in VOLUME_KEYS:
        name = f"{project}_{key}"
        info = _inspect("volume", "inspect", name)
        labels = info["Labels"]
        _require(info["Name"] == name and info["Scope"] == info["Driver"] == "local" and not info["Options"]
                 and labels.get(PROJECT_LABEL) == project and labels.get("com.docker.compose.volume") == key,
                 "卷的实际驱动或 Compose 归属不符")
        _require(labels.get(RUN_LABEL) == run and info.get("CreatedAt"), "卷的运行标识或创建身份与本轮不符")
        volumes[key] = info
    return containers, network, volumes


def _resource_facts(containers: dict[str, Any], network: dict[str, Any], volumes: dict[str, Any]) -> dict[str, Any]:
    return {
        "network": network["Id"],
        "volumes": {key: {"name": volume["Name"], "source": volume["Mountpoint"], "created": volume["CreatedAt"]}
                    for key, volume in volumes.items()},
        "services": {service: {"id": item["Id"], "image": item["Image"],
                               "nano_cpus": item["HostConfig"]["NanoCpus"],
                               "memory": item["HostConfig"]["Memory"]}
                     for service, item in containers.items()},
    }


def _connections(origin: str) -> tuple[int, URL]:
    base = urlsplit(origin)
    _require(base.scheme == "http" and base.hostname == "127.0.0.1" and base.port and base.username is None
             and base.path in {"", "/"} and not (base.query or base.fragment),
             "MAKB_07_URL 必须是隔离 app 的 HTTP 回环源")
    observer = _pg_url(os.environ["MAKB_07_OBSERVER"], os.environ, "观察者数据库连接存在歧义")
    _require(observer.host == "127.0.0.1", "观察者数据库必须使用隔离回环连接")
    assert base.port is not None
    return base.port, observer


def _connection_facts(app_port: int, observer: URL) -> dict[str, Any]:
    return {"app_port": app_port, "observer_port": observer.port, "database": observer.database}


def seal_stack() -> None:
    """Compose create 后、启动前，以实际容器、卷和网络身份封存本轮清单。"""
    prepared = _prepared(_launch_config(*ledger_candidate()))
    project, run = prepared["project"], prepared["run"]
    containers, network, volumes = _discover(project, run)
    _require(all(item["State"]["Status"] == "created" and item["State"]["Running"] is False
                 for item in containers.values()),
             "请在四服务 create 后、首次启动前封存身份")
    _check_volumes(project, containers, volumes)
    app_port, observer = _connections(os.environ["MAKB_07_URL"])
    _check_targets(containers, observer)
    for service in ("app", "worker"):
        _require(containers[service]["Image"] == prepared["image"], f"{service} 创建镜像与候选不符")
    _write_record(_record_dir() / "resources.json", {
        **prepared, "resources": _resource_facts(containers, network, volumes),
        "connections": _connection_facts(app_port, observer),
    })


def verify_stack(origin: str, kind: RevisionKind, revision: str) -> dict[str, Any]:
    """在登录和建样之前，以原有强检查核实封存的同一栈及实际绑定。"""
    try:
        app_port, observer = _connections(origin)
        assert observer.port is not None
        prepared = _prepared(_launch_config(kind, revision))
        project, run = prepared["project"], prepared["run"]
        sealed = _read_record("resources.json")
        containers, network, volumes = _discover(project, run)
        for service, item in containers.items():
            cpus, memory = LIMITS[service]
            host, state = item["HostConfig"], item["State"]
            _require(state["Running"] is True and state["Health"]["Status"] == "healthy"
                     and item["RestartCount"] == 0 and host["NanoCpus"] == int(cpus * 10**9)
                     and host["Memory"] == memory * 1024**2, f"{service} 运行、健康或配额不符")
            command = COMMANDS[service]
            _require(item["Config"]["Cmd"] == command, f"{service} 进程不符合生产四服务")
            if service in ("app", "worker"):
                _require(item["Path"] == command[0] and item["Args"] == command[1:],
                         f"{service} 实际入口进程不符合生产四服务")
                _require(item["Image"] == prepared["image"], f"{service} 运行镜像与候选不符")
        _check_network(network, containers)
        _check_volumes(project, containers, volumes)
        _check_targets(containers, observer)
        _check_port(containers["app"], "app", "8000/tcp", app_port)
        _check_port(containers["postgres"], "postgres", "5432/tcp", observer.port)
        for service in ("worker", "minio"):
            _require(not any((containers[service]["NetworkSettings"]["Ports"] or {}).values()),
                     f"{service} 仅允许隔离网络访问")

        actual = {**prepared, "resources": _resource_facts(containers, network, volumes),
                  "connections": _connection_facts(app_port, observer)}
        _require(sealed == actual, "实际资源身份或连接与创建后封存清单不一致")
        return actual
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError) as error:
        raise IsolationError(f"隔离环境元数据无法核实（{type(error).__name__}）") from None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "seal"))
    phase = parser.parse_args().phase
    try:
        if phase == "prepare":
            print(prepare_stack())
        else:
            seal_stack()
    except IsolationError as error:
        parser.exit(1, f"{error}\n")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"无法建立隔离清单（{type(error).__name__}）\n")


if __name__ == "__main__":
    main()
