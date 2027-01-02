"""仅显式运行。让本机 Docker CLI 对回环合成响应执行正式模板，不访问真实引擎。"""

import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from tests.spec07_ledger_environment import CONTAINER_FIELDS
from tests.test_spec07_ledger_environment import IDS, PROJECT, RUN_LABEL, SyntheticStack


def test_cli_projects_synthetic_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stack = SyntheticStack()
    run = "a" * 32
    fields = CONTAINER_FIELDS.replace("PROJECT_VALUE", json.dumps(PROJECT)).replace("RUN_VALUE", json.dumps(run))
    for service, item in stack.containers.items():
        item["State"].update({"Status": "created", "Running": False})
        item["State"].pop("Health")
        item["Config"]["Labels"][RUN_LABEL] = run
        item["Config"]["Env"] = [
            "DATABASE_URL=example=a", "PGDATA=example", "pgoptions=example", "PGDATA_OTHER=excluded",
            "UNRELATED=excluded",
        ]
        if service == "worker":
            item["State"]["Health"] = {"Status": "healthy", "Log": [{"Output": "excluded", "ExitCode": 0}]}

    class SyntheticEngine(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_HEAD(self) -> None:
            assert self.path == "/_ping"
            self.send_response(200)
            self.send_header("Api-Version", "1.51")
            self.send_header("Ostype", "linux")
            self.end_headers()

        def do_GET(self) -> None:
            service = next(key for key, cid in IDS.items() if self.path.endswith(f"/containers/{cid}/json"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(stack.containers[service]).encode())

    expected = {"app": ["DATABASE_URL=example=a", "pgoptions=example"],
                "worker": ["DATABASE_URL=example=a", "pgoptions=example"],
                "postgres": ["PGDATA=example"], "minio": []}
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), SyntheticEngine) as engine:
        thread = Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        try:
            for name, cid in IDS.items():
                output = subprocess.check_output((
                    "docker", "--config", str(tmp_path), "--host", f"tcp://127.0.0.1:{engine.server_port}",
                    "inspect", "--type=container", "--format", fields, cid,
                ), text=True, encoding="utf-8", timeout=15)
                assert "excluded" not in output
                [projected] = json.loads(output)
                assert projected["Id"] == cid and projected["Config"]["Env"] == expected[name]
                print(name, "合成 CLI 投影通过", len(expected[name]))
        finally:
            engine.shutdown()
            thread.join()
