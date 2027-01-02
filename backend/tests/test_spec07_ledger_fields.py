"""e1271 核对正式台账只读投影，全程拦截容器命令。"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests import spec07_ledger_environment as environment
from tests.test_spec07_ledger_environment import (
    APP_PORT,
    BASE,
    IDS,
    IMAGE,
    OLD_RUN,
    PG_PORT,
    PROJECT,
    RUN_LABEL,
    SyntheticStack,
    label_created_stack,
)

ORIGIN = f"http://127.0.0.1:{APP_PORT}"
APP_FIELDS = {
    "DATABASE_URL", "STORAGE_BACKEND", "MINIO_ENDPOINT", "MINIO_BUCKET", "MINIO_SECURE",
    "MAKB_EXTERNAL_EVIDENCE_ORIGINS", "PGHOSTADDR", "PGSERVICE", "PGOPTIONS",
}
POSTGRES_FIELDS = {"PG_MAJOR", "PGDATA", "POSTGRES_DB", "POSTGRES_INITDB_WALDIR"}
EXPECTED_FIELDS = {
    "app": APP_FIELDS, "worker": APP_FIELDS, "postgres": POSTGRES_FIELDS, "minio": set(),
}
UNRELATED = "SYNTHETIC_UNRELATED_FIELD=e1271-unused"
NEAR_MATCH = "PG_MAJOR_BACKUP=unrelated"


def allowed_projection(template: str) -> dict[str, set[str]]:
    surrounding, env_marker, after_env = template.partition('"Env"')
    assert env_marker, "应由源端返回逐服务投影"
    env_template, close, rest = after_env.partition("]")
    assert close and ".Config.Env" not in surrounding + rest
    assert not re.search(r"{{\s*(?:json\s+)?\.(?:Config)?\s*}}", surrounding + rest)
    actions = [item.strip(" -\t\n") for item in re.findall(r"{{(.*?)}}", env_template, re.DOTALL)]
    assert actions.count("range .Config.Env") == 1
    assert '$key := upper (index (split . "=") 0)' in actions
    assert actions.count("json .") == 2
    projections: dict[str, set[str]] = {service: set() for service in EXPECTED_FIELDS}
    branches = [i for i, action in enumerate(actions) if re.match(r"(?:else )?if eq \$service ", action)]
    assert len(branches) == 2
    for start in branches:
        services = re.findall(r'"([a-z]+)"', actions[start])
        assert services and all(service in EXPECTED_FIELDS for service in services)
        condition = actions[start + 1]
        assert condition.startswith("if eq $key ")
        assert actions[start + 2:start + 6] == ["$sep", "json .", '$sep = ","', "end"]
        fields = set(re.findall(r'"([A-Z][A-Z0-9_]+)"', condition))
        for service in services:
            projections[service] = fields
    return projections


@pytest.fixture
def synthetic_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[SyntheticStack, list[tuple[str, tuple[str, ...], str]]]:
    stack = SyntheticStack()
    inspections: list[tuple[str, tuple[str, ...], str]] = []
    database_url = "postgresql+psycopg://fixture@postgres:5432/isolated"
    for service, item in stack.containers.items():
        values = item["Config"]["Env"]
        if service == "minio":
            values[:] = []
        elif service in {"app", "worker"}:
            values[0] = f"DATABASE_URL={database_url}"
        values.extend((UNRELATED, NEAR_MATCH))

    def intercept(args: tuple[str, ...], **_kwargs: Any) -> str:
        assert args[0] == "docker", "只允许拦截合成容器元数据命令"
        output = stack.command(args)
        if args[1:3] == ("inspect", "--type=container"):
            (service,) = (name for name, container in IDS.items() if args[-1] == container)
            inspections.append((service, args, output))
        return output

    monkeypatch.setattr(environment.subprocess, "check_output", intercept)
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "PGHOSTADDR", "PGSERVICE", "PGOPTIONS",
                 "MAKB_07_LEDGER_TREE", "MAKB_07_LEDGER_BASE", "MAKB_07_LEDGER_RUN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "MAKB_07_LEDGER_SHA": BASE,
        "MAKB_07_LEDGER_PROJECT": PROJECT,
        "MAKB_07_LEDGER_IMAGE": IMAGE,
        "MAKB_07_LEDGER_MANIFEST": str(tmp_path / "manifest"),
        "MAKB_07_URL": ORIGIN,
        "MAKB_07_OBSERVER": f"postgresql+psycopg://fixture@127.0.0.1:{PG_PORT}/isolated",
    }.items():
        monkeypatch.setenv(name, value)
    run = environment.prepare_stack()
    label_created_stack(stack, run, monkeypatch)
    environment.seal_stack()
    for item in stack.containers.values():
        item["State"] = {"Status": "running", "Running": True, "Health": {"Status": "healthy"}}
    return stack, inspections


def test_e5_formal_reader_requests_only_exact_fields_at_source(
    synthetic_boundary: tuple[SyntheticStack, list[tuple[str, tuple[str, ...], str]]],
) -> None:
    _, inspections = synthetic_boundary
    verified = environment.verify_stack(ORIGIN, "commit", BASE)
    assert verified["revision"] == BASE and set(verified["resources"]["services"]) == set(IDS)
    # seal 和 verify 均走同一正式边界，完整保留这两阶段的观测。
    assert sorted(service for service, _, _ in inspections) == sorted([*IDS, *IDS])
    broad = [service for service, args, _ in inspections if "--format" not in args]
    print(f"合成正常栈核验成功 容器读取={len(inspections)} 无投影读取={broad}")
    assert not broad, "正式取证读取了完整容器对象，Python 事后筛选不能消除这次读取"
    for service, args, output in inspections:
        assert args[3] == "--format" and len(args) == 6
        assert allowed_projection(args[4]) == EXPECTED_FIELDS
        (metadata,) = json.loads(output)
        fields = {entry.partition("=")[0].upper() for entry in metadata["Config"]["Env"]}
        assert fields <= EXPECTED_FIELDS[service]
        assert UNRELATED not in output and NEAR_MATCH not in output
        print(f"{service} 精确响应字段={sorted(fields)}")


def _bad_database(stack: SyntheticStack) -> None:
    stack.containers["worker"]["Config"]["Env"][0] = (
        "DATABASE_URL=postgresql+psycopg://fixture@other.invalid:5432/isolated"
    )


def _bad_redirect(stack: SyntheticStack) -> None:
    stack.containers["app"]["Config"]["Env"].append("PGHOSTADDR=192.0.2.10")


def _bad_storage(stack: SyntheticStack) -> None:
    values = stack.containers["app"]["Config"]["Env"]
    values[values.index("MINIO_ENDPOINT=minio:9000")] = "MINIO_ENDPOINT=other.invalid:9000"


def _bad_volume(stack: SyntheticStack) -> None:
    stack.containers["worker"]["Mounts"][0]["Source"] = "/fixtures/foreign-volume"


def _bad_quota(stack: SyntheticStack) -> None:
    stack.containers["worker"]["HostConfig"]["NanoCpus"] = 1_000_000_000


def _bad_identity(stack: SyntheticStack) -> None:
    stack.containers["worker"]["Config"]["Labels"][RUN_LABEL] = OLD_RUN


@pytest.mark.parametrize(("mutate", "reason"), [
    (_bad_database, "worker.*数据库"),
    (_bad_redirect, "app.*数据库"),
    (_bad_storage, "app.*MinIO"),
    (_bad_volume, "worker.*来源"),
    (_bad_quota, "worker.*配额"),
    (_bad_identity, "worker.*运行标识"),
], ids=["target", "redirect", "storage", "volume", "quota", "identity"])
def test_e5_formal_reader_still_rejects_nonisolated_metadata(
    synthetic_boundary: tuple[SyntheticStack, list[tuple[str, tuple[str, ...], str]]],
    mutate: Callable[[SyntheticStack], None], reason: str,
) -> None:
    stack, inspections = synthetic_boundary
    mutate(stack)
    before = len(inspections)
    with pytest.raises(environment.IsolationError, match=reason) as rejected:
        environment.verify_stack(ORIGIN, "commit", BASE)
    assert len(inspections) > before
    print(f"合成异常拒绝 诊断={rejected.value} 容器读取={len(inspections) - before}")
