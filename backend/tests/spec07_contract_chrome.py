"""显式运行的安装版 Chrome 核对。使用本次构建和隔离的合成工作空间。"""

import json
import os
import subprocess
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.modules.exploration.models import ExplorationAsset
from app.modules.system.models import AuditLog
from tests.test_mcp_enterprise_contract import serve_http
from tests.test_spec07_contract_scope import load_originals
from tests.test_spec07_exploration_protected import sandbox
from tests.test_system_contract import OpenClient, admin_token


def test_contract_source_review_in_chrome(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = Path(os.environ["MAKB_07_ARTIFACTS"]).resolve()
    folder.mkdir(exist_ok=False)
    dist = Path(os.environ["FRONTEND_DIST_DIR"]).resolve(strict=True)
    assert (dist / "index.html").is_file()
    assert Path(os.environ["MAKB_07_CHROME"]).is_file()
    driver = Path(__file__).resolve().parents[2] / "frontend/tests/spec07-source-confirm.mjs"
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-source-browser")
        load_originals(site)
        finance = site.sign_in("财务总监")
        reader = site.sign_in("销售总监")
        actor = site.account("财务总监")["user_id"]
        details = json.dumps({
            "token": finance["Authorization"].removeprefix("Bearer "), "workspace": site.id,
            "reader": reader["Authorization"].removeprefix("Bearer "),
            "space": site.seed["knowledge_space_id"],
        })
        with serve_http(sqlite_inline_worker=False) as origin:
            monkeypatch.setenv("MAKB_07_URL", origin)
            subprocess.run(["node", str(driver), str(folder)], input=details.encode(), timeout=150, check=True)
        report = json.loads((folder / "browser.json").read_text(encoding="utf-8"))
        with cast(FastAPI, client.app).state.session_factory() as db:
            assert report["reader_isolated"] and report["reopened"] and report["writes"] == []
            assert db.scalar(select(ExplorationAsset.id).where(
                ExplorationAsset.workspace_id == site.id, ExplorationAsset.actor_id == actor,
            )) is None
            assert db.scalar(select(AuditLog.id).where(
                AuditLog.user_id == actor, AuditLog.workspace_id == site.id,
                AuditLog.action.in_(["exploration.source.confirm", "exploration.asset.create"]),
            )) is None
            print("授权原件已两次打开，跨角色隔离，未确认、未写入资产")
