"""AC-01 安装版 Chrome 正式台账取证，仅用显式 pytest 节点启动。

终审官先核对同一固定 SHA 的干净检出、生产镜像、16 GiB 推荐档及健康常驻的
应用、Worker、PG16、对象存储四服务，另存环境与实际资源回执。只使用本次
独占栈、PG 库、证据目录，沿用原生产 Lab 的配置和受控 HTTPS 边缘服务。
在 backend 用批准的 Python 环境运行 pytest，关闭 --showlocals、浏览器调试
和网络跟踪，保留各次原始退出码及文件。环境变量只在进程中设置。

- MAKB_07_MODE=sample，MAKB_07_URL=隔离应用的 http://127.0.0.1:<端口>。
- MAKB_07_OBSERVER=该隔离库的 postgresql+psycopg 回环连接；
  MAKB_07_FDE、MAKB_07_INITIAL、MAKB_07_OPERATOR 沿用 Lab 正常登录配置。
- MAKB_07_EDGE=原验收受控网关材料目录，已有 wire.bearer 只读。
- MAKB_07_CHROME=本机安装的 Chrome 可执行文件绝对路径，
  MAKB_07_PLAYWRIGHT=既有 Node Playwright 模块的绝对路径。
- MAKB_07_LEDGER_SHA=干净检出的完整提交 SHA，镜像标记 org.opencontainers.image.revision。
- MAKB_07_LEDGER_IMAGE=固定生产镜像 ID，MAKB_07_LEDGER_PROJECT=本次独占 Compose 项目。
- MAKB_07_ARTIFACTS=本次新证据目录绝对路径；首跑失败保留原目录。

先显式跑 tests/spec07_ledger_chrome.py::test_external_ledger_chrome_preflight
做全量建样、只读核对原单样本和独立空间动作首屏 1 笔预检。正式使用新空间和 Profile，
跑 tests/spec07_ledger_chrome.py::test_external_ledger_chrome_pages。以财务专员
正常登录，已完成首屏 → 跳至第 2501 页 → 输入 SA-S1-LOAD- 回首屏，再切换
异常补偿重复同样动作。每组首笔由该业务操作触发，其余用台账工具栏的刷新，
每次校验精确参数与同笔更新。没有为留证额外读台账。原 HTTP 组沿用
tests/spec07_production_actions.py::test_external_ledger_pages 独立运行和留证。
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select, text

from app.infra.raw_warehouse import workspace_namespace
from app.modules.external_actions.models import Step
from tests.spec07_ledger_chrome_driver import DRIVER
from tests.spec07_ledger_chrome_probe import PROBE
from tests.spec07_ledger_environment import IsolationError, verify_stack
from tests.spec07_production import Case
from tests.spec07_production_actions import CONTROL, RUNS, configure
from tests.spec07_production_locks import Lab, lab  # noqa: F401
from tests.spec07_samples import SAMPLES, WARM
from tests.test_spec07_actions_perf import seed_ledgers
from tests.test_system_contract import API, assert_status

pytestmark = pytest.mark.slow


def ledger_groups() -> list[Case]:
    groups = []
    for route, status, start, tab, label, activate in (
        ("runs", "completed", 100_000, "外部动作台账", "已完成", "login"),
        ("compensations", "compensation", 200_000, "异常补偿", "待核平", "tab"),
    ):
        for name, q, offset, transition in (
            ("first", "", 0, activate),
            ("page", "", 50_000, "jump"),
            ("query", "SA-S1-LOAD-", 0, "filter"),
        ):
            groups.append({
                "name": f"{route}-{name}", "route": route, "status": status, "start": start,
                "tab": tab, "label": label, "q": q, "offset": offset, "transition": transition,
            })
    return groups


def _commit_identity(origin: str, sha: str) -> Case:
    if os.environ.get("MAKB_07_LEDGER_TREE") or os.environ.get("MAKB_07_LEDGER_BASE"):
        raise IsolationError("正式提交取证与树取证的环境变量互斥")
    checkout = Path(__file__).resolve().parents[2]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    changes = subprocess.check_output(["git", "status", "--porcelain"], cwd=checkout, text=True)
    if not re.fullmatch("[a-f0-9]{40}", sha) or head != sha or changes.strip():
        raise IsolationError("正式取证要求干净检出且 HEAD 与 MAKB_07_LEDGER_SHA 一致")
    return {"commit": sha, **verify_stack(origin, "commit", sha)}


def browser_environment(mode: str) -> tuple[Path, str, int]:
    required = ("MAKB_07_URL", "MAKB_07_OBSERVER", "MAKB_07_FDE", "MAKB_07_INITIAL", "MAKB_07_OPERATOR",
                "MAKB_07_EDGE", "MAKB_07_CHROME", "MAKB_07_PLAYWRIGHT",
                "MAKB_07_ARTIFACTS")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        pytest.fail("缺少正式配置 " + ", ".join(missing), pytrace=False)
    if os.environ.get("MAKB_07_MODE") != "sample":
        pytest.fail("安装版 Chrome 入口要求 MAKB_07_MODE=sample", pytrace=False)
    chrome = Path(os.environ["MAKB_07_CHROME"])
    chrome_name = chrome.name.lower()
    if os.name == "nt":
        installed = (chrome_name == "chrome.exe" and chrome.parent.name.lower() == "application"
                     and chrome.parent.parent.name.lower() in {"chrome", "chrome beta", "chrome dev", "chrome sxs"})
    else:
        installed = chrome_name in {"google-chrome", "google-chrome-stable"}
    if not (installed and chrome.is_absolute() and chrome.is_file()):
        pytest.fail("MAKB_07_CHROME 必须指向安装版 Google Chrome", pytrace=False)
    playwright = Path(os.environ["MAKB_07_PLAYWRIGHT"])
    if not playwright.is_absolute() or not playwright.exists() or not shutil.which("node"):
        pytest.fail("需要 Node 和 MAKB_07_PLAYWRIGHT 指定的已安装模块", pytrace=False)
    base = urlsplit(os.environ["MAKB_07_URL"])
    if (base.scheme != "http" or base.hostname != "127.0.0.1" or not base.port or base.username is not None
            or base.path not in {"", "/"} or base.query or base.fragment):
        pytest.fail("MAKB_07_URL 必须是隔离应用的 HTTP 回环源", pytrace=False)
    checkout = Path(__file__).resolve().parents[2]
    artifacts = Path(os.environ["MAKB_07_ARTIFACTS"])
    if not artifacts.is_absolute() or artifacts.resolve().is_relative_to(checkout):
        pytest.fail("MAKB_07_ARTIFACTS 要求仓外绝对路径", pytrace=False)
    folder = artifacts / mode
    folder.mkdir(parents=True, exist_ok=False)
    # 第三项是同一隔离副本入口传递的只读校验 SQL 超时。
    return folder, f"http://{base.netloc}", 5


def seed_ledger_case(site: Lab, edge_token: str) -> tuple[Case, int, int]:
    seed = site.seed()
    workspace = seed["workspace"]["id"]
    foreign = site.seed()["workspace"]["id"]
    chair = site.as_role(seed, "老板")
    sales = site.get(f"{API}/auth/me", site.as_role(seed, "销售专员"))
    step = configure(site, workspace, chair, edge_token)
    control = site.get(CONTROL, chair)
    response = site.client.put(CONTROL, headers=chair, json={
        "version": control["version"], "mode": "replay", "halted": False,
    })
    assert_status(response, 200)
    run = site.client.post(RUNS, headers=chair, json={
        "order_no": "HX-SO-CASH-A", "idempotency_key": "ledger-seed", "steps": [step],
    })
    assert_status(run, 202)
    run_id = run.json()["id"]
    seed_ledgers(site.db, workspace, foreign, sales, run_id)
    account, = (row for row in seed["accounts"] if row["role"] == "财务专员")
    return account, workspace, run_id


def statistics(site: Lab, workspace: int) -> list[Case]:
    """只读 PG 统计视图，不预跑列表或原单 SQL，不改变分析状态。"""
    with site.db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        return [dict(row) for row in db.execute(text("""
            SELECT schemaname, relname, n_live_tup, analyze_count, autoanalyze_count,
                   last_analyze::text, last_autoanalyze::text
            FROM pg_stat_user_tables
            WHERE (schemaname = :schema AND relname = 'raw_sales_orders')
               OR (schemaname = current_schema() AND relname IN
                  ('external_run', 'external_step'))
            ORDER BY schemaname, relname
        """), {"schema": workspace_namespace(workspace)}).mappings()]


def check_seed_steps(site: Lab, workspace: int, run_id: int, statement_timeout: int) -> None:
    with site.db() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        db.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                   {"timeout": f"{statement_timeout}s"})
        positions = db.scalars(select(Step.position).where(
            Step.workspace_id == workspace, Step.run_id == run_id,
        )).all()
        # 十万行复制这一笔回放的步骤位置。公开响应不含 position。
        assert list(positions) == [0], "种子必须恰有位置 0 的步骤"


def chrome_ledger(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, *, preflight: bool) -> None:
    mode = "ledger-chrome-preflight" if preflight else "ledger-chrome-formal"
    sha = os.environ.get("MAKB_07_LEDGER_SHA", "")
    try:
        folder, origin, statement_timeout = browser_environment(mode)
    except (OSError, ValueError) as error:
        pytest.fail(f"正式取证配置无法核实（{type(error).__name__}）", pytrace=False)
    verified_pages(request, monkeypatch, folder, origin, statement_timeout, sha,
                   lambda: _commit_identity(origin, sha), preflight=preflight)


def verified_pages(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, folder: Path, origin: str,
    statement_timeout: int, candidate: str, identity: Callable[[], Case], *, preflight: bool,
) -> None:
    def capture(name: str) -> Case:
        try:
            facts = identity()
            (folder / name).write_text(json.dumps(facts, indent=2), encoding="utf-8")
        except IsolationError as error:
            pytest.fail(str(error), pytrace=False)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            pytest.fail(f"取证身份无法核实（{type(error).__name__}）", pytrace=False)
        return facts

    before = capture("before.json")
    try:
        sample_pages(request, monkeypatch, folder, origin, statement_timeout, candidate, preflight=preflight)
    finally:
        after = capture("after.json")
        if before != after:
            pytest.fail("取证前后隔离栈身份改变", pytrace=False)


def sample_pages(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, folder: Path, origin: str,
    statement_timeout: int, candidate: str, *, preflight: bool,
) -> None:
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, str(folder))
    evidence = folder / "ledger-setup.json"
    setup: Case = {"candidate": candidate, "preflight": preflight, "ready": False, "stage": "production-lab"}
    try:
        setup["stage"] = "edge-material"
        edge_token = (Path(os.environ["MAKB_07_EDGE"]) / "wire.bearer").read_text(encoding="ascii").strip()
        if not edge_token:
            pytest.fail("受控 HTTPS 替身缺少专用令牌", pytrace=False)
        setup["stage"] = "production-lab"
        site: Lab = request.getfixturevalue("lab")
        setup["stage"] = "seed"
        account, workspace, run_id = seed_ledger_case(site, edge_token)
        setup.update(stage="warehouse-check", workspace=workspace, seed_run=run_id)
        check_seed_steps(site, workspace, run_id, statement_timeout)
        setup["seeded_statistics"] = statistics(site, workspace)
        if len(setup["seeded_statistics"]) != 3:
            pytest.fail("原仓与台账建样统计不全，台账请求为零", pytrace=False)
        setup.update(stage="browser", ready=True, seed_step_position=0)
        groups = ledger_groups()[:1] if preflight else ledger_groups()
        args = {
            "origin": origin, "folder": str(folder), "workspace": workspace, "actor": account["user_id"],
            "username": account["username"], "password": account["initial_password"], "groups": groups,
            "warm": 0 if preflight else WARM, "formal": 1 if preflight else SAMPLES, "preflight": preflight,
        }
        result = subprocess.run(["node", "-e", PROBE + DRIVER], input=json.dumps(args), text=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800, check=False)
        setup["node_exit"] = result.returncode
        if result.returncode:
            pytest.fail(f"Chrome 取证失败，退出 {result.returncode}。见 {folder}", pytrace=False)
        setup["stage"] = "complete"
    except Exception as error:  # noqa: BLE001 - Lab/HTTP exceptions can contain credentials.
        setup["error"] = type(error).__name__
        pytest.fail(f"Chrome 取证在 {setup['stage']} 失败（{type(error).__name__}）。见 {folder}", pytrace=False)
    finally:
        with evidence.open("x", encoding="utf-8") as output:
            json.dump(setup, output, ensure_ascii=False, indent=2)


def test_external_ledger_chrome_preflight(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome_ledger(request, monkeypatch, preflight=True)


def test_external_ledger_chrome_pages(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome_ledger(request, monkeypatch, preflight=False)
