"""Plan, run and verify the backend fast shards in CI."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

BALANCED_SHARDS = 6
# 两个独立片依次排在均衡片之后。MCP 保留原来快检的 SQLite 配置和请求时限，
# 每次只跑一条旅程，测试内部的 Web 与 MCP 并发提交仍照常执行。
ISOLATED_WORKERS = {
    "tests/test_spec07_mcp_protected.py": 1,
    "tests/test_qa_offline_evidence.py": 2,
}
SHARDS = BALANCED_SHARDS + len(ISOLATED_WORKERS)
LIMIT_SECONDS = 180
LIMIT_NS = LIMIT_SECONDS * 10**9
# 真实 CI 时间戳为 Unix 纳秒，拒绝把 Unix 秒或毫秒当纳秒的回执。
MIN_UNIX_NS = 10**18

# 以 6ecb1d2 的完整诊断进程 CPU 秒估算已有模块的开销，未标定模块按用例数分配。
MODULE_COST = {
    "test_mcp_enterprise_lifecycle.py": 135,
    "test_scan_review_lifecycle.py": 126,
    "test_mcp_fde_contract.py": 121,
    "test_analytics_playbook_boundaries.py": 104,
    "test_mcp_enterprise_contract.py": 82,
    "test_system_04a_security_contract.py": 81,
    "test_mcp_draft_atomicity.py": 77,
    "test_knowledge_library_contract.py": 61,
    "test_mapping_edge_cases.py": 60,
    "test_metric_ruling_transactions.py": 60,
    "test_analytics_playbook_authorization.py": 59,
    "test_analytics_overview_order_followup.py": 51,
    "test_system_contract.py": 42,
    "test_analytics_playbook_contract.py": 42,
    "test_mcp_fde_lifecycle.py": 40,
    "test_review_delivery_paragraph.py": 39,
    "test_analytics_playbook_framework.py": 37,
    "test_metric_ruling_contract.py": 36,
    "test_analytics_overview_boundaries.py": 35,
    "test_analytics_overview_contract.py": 34,
    "test_knowledge_personal_audit.py": 32,
    "test_ruling_owner_lifecycle.py": 29,
    "test_fde_checklist_contract.py": 28,
    "test_ingestion_raw_contract.py": 27,
    "test_document_review_contract.py": 27,
    "test_review_source_binding.py": 27,
    "test_ingestion_quality_contract.py": 26,
    "test_system_04a_model_settings.py": 25,
    "test_knowledge_department_audit.py": 24,
    "test_system_04a_lifecycle.py": 24,
    "test_document_review_resilience.py": 17,
    # 0.0.7 按沙箱构建、跨端查证与写入的相对成本分摊。单个旅程可含数十次请求，
    # 而参数化的纯文本、环境和路由判定无需建库，不能按节点数等权。
    "test_spec07_exploration_assets.py": 100,
    "test_spec07_margin_behavior.py": 65,
    "test_spec07_transfer_behavior.py": 55,
    "test_spec07_margin_protected.py": 45,
    "test_spec07_exploration_protected.py": 40,
    "test_spec07_deferred.py": 35,
    "test_spec07_margin_repair4.py": 35,
    "test_spec07_margin_repair3.py": 30,
    "test_spec07_clause_scope.py": 30,
    "test_spec07_monitor_history.py": 25,
    "test_spec07_document_purpose.py": 25,
    "test_spec07_legacy_titles.py": 20,
    "test_spec07_clause_intent.py": 20,
    "test_spec07_margin_repair2.py": 20,
    "test_spec07_transfer_protected.py": 20,
    "test_spec07_preview_states.py": 20,
    "test_spec07_source_wrap.py": 15,
    "test_spec07_binding_release.py": 15,
    "test_spec07_legacy_download.py": 15,
    "test_spec07_ledger_environment.py": 2,
    "test_spec07_clause_evidence.py": 1,
    "test_spec07_excerpt_lines.py": 1,
    "test_spec07_excerpt_boundaries.py": 1,
    "test_spec07_exploration_repair.py": 1,
    # 523 条快检断言的 JUnit 耗时合计 0.873 秒，实际 OCR 和 Golden 回放属于慢检。
    "test_ocr_golden_04b.py": 1,
}


class GateError(ValueError):
    pass


def fingerprint(nodes: list[str]) -> dict:
    if not isinstance(nodes, list) or not nodes or any(
        not isinstance(node, str) or not node for node in nodes
    ):
        raise GateError("Missing or invalid pytest node IDs")
    if len(set(nodes)) != len(nodes):
        raise GateError("Duplicate pytest node IDs")
    ordered = json.dumps(sorted(nodes), separators=(",", ":"))
    return {"count": len(nodes), "sha256": hashlib.sha256(ordered.encode("ascii")).hexdigest()}


def module_path(path: str) -> bool:
    return (
        isinstance(path, str)
        and path.startswith("tests/")
        and path.endswith(".py")
        and "\\" not in path
        and not {".", "..", ""}.intersection(path.split("/"))
    )


def plan(nodes: list[str]) -> list[dict]:
    fingerprint(nodes)
    by_module = defaultdict(list)
    for node in nodes:
        module = node.split("::", 1)[0]
        if not module_path(module):
            raise GateError(f"Unsupported pytest module in fast collection: {module}")
        by_module[module].append(node)

    for module in ISOLATED_WORKERS:
        if module not in by_module:
            raise GateError(f"Missing isolated fast module: {module}")
    weights = {
        module: MODULE_COST.get(Path(module).name, len(ids))
        for module, ids in by_module.items() if module not in ISOLATED_WORKERS
    }
    groups: list[list[str]] = [[] for _ in range(BALANCED_SHARDS)]
    totals = [0] * BALANCED_SHARDS
    for module in sorted(weights, key=lambda name: (-weights[name], name)):
        index = totals.index(min(totals))
        groups[index].append(module)
        totals[index] += weights[module]
    groups.extend([module] for module in ISOLATED_WORKERS)

    return [
        {"modules": sorted(group), **fingerprint([node for m in group for node in by_module[m]])}
        for group in groups
    ]


def check_plan(planned: list[dict]) -> None:
    if not isinstance(planned, list) or len(planned) != SHARDS:
        raise GateError(f"Expected a plan for exactly {SHARDS} fast shards")
    assigned = set()
    for shard in planned:
        if not isinstance(shard, dict):
            raise GateError("Malformed fast shard plan")
        modules = shard.get("modules")
        count, digest = shard.get("count"), shard.get("sha256")
        if (
            not isinstance(modules, list)
            or not modules
            or not all(module_path(module) for module in modules)
            or type(count) is not int
            or count < len(modules)
            or not isinstance(digest, str)
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            raise GateError("Malformed fast shard plan")
        for module in modules:
            if module in assigned:
                raise GateError(f"Module planned more than once: {module}")
            assigned.add(module)
    for index, module in enumerate(ISOLATED_WORKERS, start=BALANCED_SHARDS):
        if planned[index]["modules"] != [module]:
            raise GateError(f"Expected only the isolated module in fast shard {index}: {module}")


def check_coverage(shard: dict, actual: dict, index: int) -> None:
    if (
        not isinstance(actual, dict)
        or type(actual.get("count")) is not int
        or actual["count"] != shard["count"]
        or actual.get("sha256") != shard["sha256"]
    ):
        raise GateError(f"Fast shard {index} did not execute its exact planned node IDs")


def verify(planned: list[dict], reports: dict, prepare_result: str, matrix_result: str) -> int:
    if prepare_result != "success" or matrix_result != "success":
        raise GateError(
            f"Required jobs did not succeed: prepare={prepare_result}, fast={matrix_result}"
        )
    check_plan(planned)
    if not isinstance(reports, dict) or set(reports) != {f"shard_{i}" for i in range(SHARDS)}:
        raise GateError("Missing or unexpected fast shard reports")

    starts, ends = [], []
    for index, shard in enumerate(planned):
        actual = reports[f"shard_{index}"]
        check_coverage(shard, actual, index)
        start, end = actual.get("start_ns"), actual.get("end_ns")
        if type(start) is not int or type(end) is not int or not MIN_UNIX_NS <= start < end:
            raise GateError(f"Invalid clock readings for fast shard {index}")
        starts.append(start)
        ends.append(end)
    span = max(ends) - min(starts)
    if span > LIMIT_NS:
        raise GateError(f"Combined fast span {span / 10**9:.9f}s exceeds 180 seconds")
    return span


# 这些 pytest hook 由 CI 显式加载。并行模式只由控制进程写报告。
_finished: list[str] = []
_skipped: set[str] = set()


def pytest_runtest_logfinish(nodeid):
    _finished.append(nodeid)


def pytest_runtest_logreport(report):
    # 即使硬超时截断最终摘要，仍可从控制进程日志定位已经失败的节点。
    if report.failed and "PYTEST_XDIST_WORKER" not in os.environ:
        print(f"\nFAILED [{report.when}] {report.nodeid}", flush=True)
    if report.skipped:
        _skipped.add(report.nodeid)


def pytest_collectreport(report):
    if report.skipped:
        _skipped.add(report.nodeid)


def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):
        return
    collecting = session.config.getoption("collectonly")
    nodes = [item.nodeid for item in session.items] if collecting else _finished
    report = {"nodes": nodes, "skipped": sorted(_skipped)}
    Path(os.environ["MAKB_FAST_REPORT"]).write_text(json.dumps(report), encoding="utf-8")


def read_nodes(report: object) -> list[str]:
    if not isinstance(report, dict):
        raise GateError("Malformed pytest report")
    nodes, skipped = report.get("nodes"), report.get("skipped")
    if not isinstance(nodes, list) or not isinstance(skipped, list):
        raise GateError("Malformed pytest report: expected node ID lists")
    if any(not isinstance(node, str) or not node for node in [*nodes, *skipped]):
        raise GateError("Malformed pytest report: expected nonempty node IDs")
    if skipped:
        raise GateError(f'Pytest skipped: {", ".join(skipped)}')
    return nodes


def run_pytest(args: list[str], *, timed: bool = False) -> tuple[list[str], int, int]:
    command = ["uv", "run", "pytest", "-m", "not slow", *args, "-p", "fast_ci"]
    if timed:
        timeout = shutil.which("timeout")
        if timeout is None:
            raise GateError("GNU timeout is required for the fast shard")
        command = [timeout, "--kill-after=5s", f"{LIMIT_SECONDS}s", *command]
    with tempfile.TemporaryDirectory(prefix="makb-fast-ci-") as directory:
        path = Path(directory) / "pytest.json"
        pythonpath = [str(Path(__file__).resolve().parent)]
        if os.environ.get("PYTHONPATH"):
            pythonpath.append(os.environ["PYTHONPATH"])
        env = dict(os.environ, MAKB_FAST_REPORT=str(path), PYTHONPATH=os.pathsep.join(pythonpath))
        start_ns = time.time_ns()
        subprocess.run(command, env=env, check=True)
        end_ns = time.time_ns()
        return read_nodes(json.loads(path.read_text(encoding="utf-8"))), start_ns, end_ns


def job_output(name: str, value: object) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        print(f"{name}={json.dumps(value, separators=(',', ':'))}", file=stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan")
    shard_parser = commands.add_parser("run")
    shard_parser.add_argument("shard", type=int, choices=range(SHARDS))
    commands.add_parser("verify")
    args = parser.parse_args()

    if args.command == "plan":
        nodes, _, _ = run_pytest(["--collect-only", "-n", "0", "-qq"])
        planned = plan(nodes)
        for index, shard in enumerate(planned):
            print(f'Fast shard {index}: {shard["count"]} cases in {len(shard["modules"])} modules')
        job_output("plan", planned)
        return

    planned = json.loads(os.environ["FAST_PLAN"] or "null")
    if args.command == "run":
        check_plan(planned)
        shard = planned[args.shard]
        workers = ISOLATED_WORKERS.get(shard["modules"][0])
        worker_cap = [f"--maxprocesses={workers}"] if workers else []
        nodes, start_ns, end_ns = run_pytest(["-n", "auto", *worker_cap, *shard["modules"]], timed=True)
        actual = fingerprint(nodes)
        check_coverage(shard, actual, args.shard)
        job_output(f"shard_{args.shard}", {**actual, "start_ns": start_ns, "end_ns": end_ns})
        return

    outputs = json.loads(os.environ["FAST_OUTPUTS"] or "{}")
    if not isinstance(outputs, dict):
        raise GateError("Malformed fast shard outputs")
    reports = {key: json.loads(value) for key, value in outputs.items()}
    span = verify(planned, reports, os.environ["PREPARE_RESULT"], os.environ["FAST_RESULT"])
    count = sum(shard["count"] for shard in planned)
    print(f"All {count} fast cases accounted for in {span / 10**9:.9f}s")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"pytest command failed with exit {exc.returncode}", file=sys.stderr)
        raise SystemExit(exc.returncode) from exc
    except (KeyError, OSError, ValueError) as exc:
        print(f"Fast CI gate failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
