"""将 App 前端契约连接到已装配实际权限、落仓及原件的临时 HTTP 实例。"""

import os
import socket
from pathlib import Path
from shutil import which
from subprocess import run
from threading import Thread
from time import monotonic, sleep

import pytest
import uvicorn
from fastapi import FastAPI
from test_analytics_playbook_contract import PlaybookCase
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414

from tests.test_system_contract import EMPLOYEE_PASSWORD


@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_S2_UI_CONTRACT"),
    reason="按独立前端任务运行时未启用 S2 临时 HTTP 联测",
)
def test_live_otc_workbench(playbook_case: PlaybookCase) -> None:
    app = playbook_case.client.app
    assert isinstance(app, FastAPI)
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        # TestClient 已运行这个实例的生命周期，这里仅开放外部 HTTP 传输。
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while thread.is_alive() and not server.started and monotonic() < deadline:
                sleep(0.05)
            assert server.started, "隔离的联测 HTTP 实例未能启动"
            env = {
                **os.environ,
                "MAKB_S2_UI_ORIGIN": origin,
                "MAKB_S2_UI_PASSWORD": EMPLOYEE_PASSWORD,
            }
            chrome_script = os.environ.get("MAKB_S2_CHROME_SCRIPT")
            if chrome_script:
                node = which("node")
                assert node is not None
                command = [node, chrome_script]
            else:
                pnpm = which("pnpm.cmd" if os.name == "nt" else "pnpm")
                assert pnpm is not None
                command = [pnpm, "test", "--maxWorkers=1", "otc-workbench.test.tsx"]
            result = run(command, cwd=frontend, env=env, timeout=120, check=False)
            assert result.returncode == 0, f"前端公开入口契约退出 {result.returncode}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "隔离的联测 HTTP 实例未在时限内停止"
