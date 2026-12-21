"""经恢复脚本入口校验 Compose 健康等待及超时回滚。"""

import hashlib
import io
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

DEPLOY = Path(__file__).resolve().parents[1]
SCRIPT = DEPLOY / "scripts" / "backup_restore.py"
OFFLINE_PROBE = {
    "Test": ["CMD", "fixture-probe"],
    "StartPeriod": 120_000_000_000,
    "Interval": 5_000_000_000,
    "Timeout": 3_000_000_000,
    "Retries": 3,
}
STANDARD_PROBE = OFFLINE_PROBE | {"StartPeriod": 15_000_000_000}


def make_archive(path: Path) -> None:
    coverage = {"metadata": "metadata.dump", "duckdb": "app-data.tar", "objects": "minio-data.tar"}
    manifest = {"format": 1, "mode": "compose", "metadata_kind": "pg_dump", "coverage": coverage}
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name in coverage.values():
        (path / name).write_bytes(b"fixture")
    lines = [
        f"{hashlib.sha256(entry.read_bytes()).hexdigest()}  {entry.name}\n"
        for entry in sorted(path.iterdir())
    ]
    (path / "SHA256SUMS").write_bytes("".join(lines).encode("utf-8"))


class RestoreWaitTest(unittest.TestCase):
    def invoke_restore(self, probes, *, worker_running=True, fail_worker_once=False):
        worker_ids = [f"worker-{index}" for index in range(len(probes))]
        worker_probes = dict(zip(worker_ids, probes, strict=True))
        services = ("app", "postgres", "minio")
        health_waits = []
        commands = []
        failures = []
        volume = MagicMock()
        volume.__enter__.return_value = volume
        volume.stdout.readline.return_value = "ready\n"
        volume.wait.return_value = 0

        def docker(command, **kwargs):
            commands.append(command)
            output = ""
            if command[:2] == ["docker", "compose"]:
                match command[8:]:
                    case ["config", "--services"]:
                        output = "\n".join((*services, "worker") if worker_ids else services)
                    case ["ps", "-a", "-q", "worker"]:
                        output = "\n".join(worker_ids)
                    case ["ps", "-a", "-q", service] if service in services:
                        output = service
                    case ["up", *options]:
                        self.assertIn("--wait", options)
                        seconds = int(options[options.index("--wait-timeout") + 1])
                        health_waits.append((options[-1], seconds, options))
                        if options[-1] == "worker" and fail_worker_once and not failures:
                            failures.append(command)
                            raise subprocess.CalledProcessError(1, command)
                    case ["stop", *_]:
                        pass
                    case _:
                        self.fail(f"意外 Compose 命令：{command[8:]}")
            elif command[:4] == ["docker", "inspect", "--format", "{{.State.Status}}"]:
                output = "exited" if command[-1] in worker_ids and not worker_running else "running"
            elif command[:4] == ["docker", "inspect", "--format", "{{json .Config.Healthcheck}}"]:
                output = "\n".join(json.dumps(worker_probes[container]) for container in command[4:])
            elif command[:2] == ["docker", "inspect"] and command[-1] in services:
                name = command[-1]
                output = json.dumps([{
                    "Id": name, "Image": "fixture-image", "State": {"Running": True},
                    "Mounts": [{"Type": "volume", "Name": name, "Destination": "/data"}],
                    "Config": {"Env": [
                        "POSTGRES_USER=fixture", "STORAGE_BACKEND=local",
                        "STORAGE_LOCAL_ROOT=/data/objects", "DATABASE_URL=postgresql://postgres/fixture",
                    ]},
                }])
            elif command[:3] != ["docker", "exec", "-i"]:
                self.fail(f"意外 Docker 命令：{command[:4]}")
            return subprocess.CompletedProcess(command, 0, stdout=output)

        errors = io.StringIO()
        with tempfile.TemporaryDirectory() as private_dir:
            archive = Path(private_dir)
            make_archive(archive)
            env = {
                "BACKUP_MODE": "compose",
                "BACKUP_ENV_FILE": str(archive / "fixture.env"),
                "BACKUP_COMPOSE_OVERRIDE": str(archive / "fixture.json"),
            }
            with (
                patch.dict(os.environ, env),
                patch.object(sys, "argv", [str(SCRIPT), "restore", str(DEPLOY), str(archive)]),
                patch.object(signal, "signal"),
                patch.object(subprocess, "run", side_effect=docker),
                patch.object(subprocess, "Popen", return_value=volume),
                redirect_stdout(io.StringIO()),
                redirect_stderr(errors),
            ):
                if fail_worker_once:
                    with self.assertRaises(SystemExit) as exit_context:
                        runpy.run_path(str(SCRIPT), run_name="__main__")
                    self.assertEqual(exit_context.exception.code, 1)
                else:
                    runpy.run_path(str(SCRIPT), run_name="__main__")
        volume.stdin.write.assert_called_once_with("rollback\n" if fail_worker_once else "commit\n")
        swaps = [command for command in commands if command[:5] == ["docker", "exec", "-i", "postgres", "psql"]]
        self.assertEqual(len(swaps), 2 if fail_worker_once else 1)
        return health_waits, errors.getvalue()

    def test_offline_overlay_waits_for_slowest_existing_worker_replica(self):
        waits, _ = self.invoke_restore([STANDARD_PROBE, OFFLINE_PROBE])
        self.assertEqual([(service, timeout) for service, timeout, _ in waits],
                         [("minio", 90), ("app", 90), ("worker", 148)])
        self.assertIn("worker=2", waits[-1][2])

    def test_timeout_rolls_back_and_restarts_with_the_same_budget(self):
        waits, errors = self.invoke_restore([OFFLINE_PROBE], fail_worker_once=True)
        self.assertEqual([timeout for service, timeout, _ in waits if service == "worker"], [148, 148])
        self.assertIn("已回滚到恢复前的数据库与两个数据卷", errors)

    def test_standard_no_worker_and_previously_stopped_worker(self):
        for probes, running, expected in (
            ([STANDARD_PROBE], True, [("worker", 90)]),
            ([None], True, [("worker", 90)]),
            ([], True, []),
            ([OFFLINE_PROBE], False, []),
        ):
            with self.subTest(probes=probes, running=running):
                waits, _ = self.invoke_restore(probes, worker_running=running)
                self.assertEqual([(service, timeout) for service, timeout, _ in waits],
                                 [("minio", 90), ("app", 90), *expected])


if __name__ == "__main__":
    unittest.main()
