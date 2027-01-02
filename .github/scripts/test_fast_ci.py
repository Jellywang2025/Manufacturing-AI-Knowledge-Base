import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fast_ci import (
    SHARDS,
    GateError,
    fingerprint,
    main,
    plan,
    pytest_runtest_logreport,
    read_nodes,
    verify,
)

SECOND = 10**9
START = 1_790_000_000 * SECOND
OFFLINE_QA = "tests/test_qa_offline_evidence.py"
LIVE_MCP = "tests/test_spec07_mcp_protected.py"
NODES = [
    "tests/test_mcp_enterprise_lifecycle.py::test_scope",
    "tests/test_scan_review_lifecycle.py::test_image",
    "tests/test_analytics_playbook_boundaries.py::test_rollup",
    "tests/test_knowledge_library_contract.py::test_library",
    "tests/test_mcp_draft_atomicity.py::test_draft",
    "tests/test_spec07_margin_behavior.py::test_margin",
    "tests/test_new.py::test_added[甲]",
    "tests/test_new.py::test_added[乙]",
    f"{LIVE_MCP}::test_compare",
    f"{LIVE_MCP}::test_stop[sqlite]",
    f"{OFFLINE_QA}::test_answer[one]",
    f"{OFFLINE_QA}::test_answer[two]",
    "tests/other/test_qa_offline_evidence.py::test_unrelated",
]


class FastGateTest(unittest.TestCase):
    def setUp(self):
        self.plan = plan(NODES)
        self.results = {}
        for index, shard in enumerate(self.plan):
            nodes = [node for node in NODES if node.split("::")[0] in shard["modules"]]
            self.results[f"shard_{index}"] = {
                **fingerprint(nodes),
                "start_ns": START + index * 5 * SECOND,
                "end_ns": START + (180 - (SHARDS - 1 - index) * 5) * SECOND,
            }

    def test_modules_stay_together_and_new_cases_are_included(self):
        groups = [module for shard in self.plan for module in shard["modules"]]
        self.assertEqual(len(groups), len(set(groups)))
        self.assertIn("tests/test_new.py", groups)
        self.assertEqual(sum(shard["count"] for shard in self.plan), len(NODES))
        self.assertEqual(self.plan, plan(list(reversed(NODES))))
        self.assertEqual(verify(self.plan, self.results, "success", "success"), 180 * SECOND)

    def test_cross_shard_delay_breaks_gate_even_when_each_shard_fits(self):
        self.results[f"shard_{SHARDS - 1}"]["end_ns"] += 1
        for report in self.results.values():
            self.assertLess(report["end_ns"] - report["start_ns"], 180 * SECOND)
        with self.assertRaisesRegex(GateError, "exceeds 180"):
            verify(self.plan, self.results, "success", "success")

    def test_workflow_runs_and_reports_every_planned_shard(self):
        workflow = Path(__file__).resolve().parents[1] / "workflows" / "ci.yml"
        jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
        job = jobs["backend-fast"]
        self.assertEqual(job["strategy"]["matrix"]["shard"], list(range(SHARDS)))
        self.assertEqual(job["outputs"], {
            f"shard_{i}": f"${{{{ steps.fast.outputs.shard_{i} }}}}" for i in range(SHARDS)
        })
        self.assertIn("backend-fast", jobs["backend"]["needs"])

    def test_controller_reports_failure_before_the_final_summary(self):
        report = SimpleNamespace(failed=True, skipped=False, when="call", nodeid=NODES[0])
        with patch.dict(os.environ, clear=True), patch("builtins.print") as output:
            pytest_runtest_logreport(report)
            os.environ["PYTEST_XDIST_WORKER"] = "gw0"
            pytest_runtest_logreport(report)
            output.assert_called_once_with(f"\nFAILED [call] {NODES[0]}", flush=True)

    def test_live_mcp_and_offline_qa_are_isolated_in_separate_shards(self):
        self.assertEqual(len(self.plan), 8)
        for index, module in ((6, LIVE_MCP), (7, OFFLINE_QA)):
            self.assertEqual(self.plan[index]["modules"], [module])
            expected = [node for node in NODES if node.split("::", 1)[0] == module]
            self.assertEqual(self.results[f"shard_{index}"]["sha256"], fingerprint(expected)["sha256"])
            misplaced = self.plan.copy()
            misplaced[0], misplaced[index] = misplaced[index], misplaced[0]
            with self.assertRaisesRegex(GateError, "isolated"):
                verify(misplaced, self.results, "success", "success")

    def test_plan_rejects_a_missing_isolated_module(self):
        for module in (LIVE_MCP, OFFLINE_QA):
            with self.subTest(module=module), self.assertRaisesRegex(GateError, "isolated"):
                plan([node for node in NODES if node.split("::", 1)[0] != module])

    def test_run_caps_only_isolated_shards_and_emits_their_receipts(self):
        for index in range(SHARDS):
            shard = self.plan[index]
            with self.subTest(index=index), tempfile.TemporaryDirectory() as directory:
                receipt = Path(directory) / "output"
                expected = [node for node in NODES if node.split("::", 1)[0] in shard["modules"]]
                report = json.dumps({"nodes": expected, "skipped": []})

                def collect(_command, *, env, check, report=report):
                    Path(env["MAKB_FAST_REPORT"]).write_text(report, encoding="utf-8")

                with (
                    patch.object(sys, "argv", ["fast_ci.py", "run", str(index)]),
                    patch.dict(os.environ, FAST_PLAN=json.dumps(self.plan), GITHUB_OUTPUT=str(receipt)),
                    patch("fast_ci.shutil.which", return_value="timeout"),
                    patch("fast_ci.subprocess.run", side_effect=collect) as runner,
                    patch("fast_ci.time.time_ns", side_effect=[START, START + SECOND]),
                ):
                    main()
                runner.assert_called_once()
                cap = {6: ["--maxprocesses=1"], 7: ["--maxprocesses=2"]}.get(index, [])
                self.assertEqual(runner.call_args.args[0], [
                    "timeout", "--kill-after=5s", "180s", "uv", "run", "pytest",
                    "-m", "not slow", "-n", "auto", *cap, *shard["modules"], "-p", "fast_ci",
                ])
                self.assertTrue(runner.call_args.kwargs["check"])
                key, payload = receipt.read_text(encoding="utf-8").split("=", 1)
                self.assertEqual(key, f"shard_{index}")
                self.assertEqual(json.loads(payload), {
                    **fingerprint(expected), "start_ns": START, "end_ns": START + SECOND,
                })

    def test_malformed_reports_fail_closed(self):
        for updates in (
            {"start_ns": "bad"},
            {"start_ns": True},
            {"start_ns": START // SECOND, "end_ns": START // SECOND + 181},
            {"start_ns": self.results["shard_0"]["end_ns"]},
            {"sha256": "0" * 64},
            {"count": self.results["shard_0"]["count"] - 1},
        ):
            with self.subTest(updates=updates), self.assertRaises(GateError):
                reports = {**self.results, "shard_0": {**self.results["shard_0"], **updates}}
                verify(self.plan, reports, "success", "success")

    def test_failed_cancelled_or_skipped_jobs_and_missing_outputs_fail(self):
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(result=result), self.assertRaises(GateError):
                verify(self.plan, self.results, "success", result)
        for name in self.results:
            with self.subTest(missing=name), self.assertRaisesRegex(GateError, "Missing or unexpected"):
                reports = {key: value for key, value in self.results.items() if key != name}
                verify(self.plan, reports, "success", "success")
        with self.assertRaisesRegex(GateError, "Missing or unexpected"):
            verify(self.plan, {**self.results, f"shard_{SHARDS}": {}}, "success", "success")

    def test_duplicate_node_is_rejected(self):
        with self.assertRaises(GateError):
            plan([*NODES, NODES[0]])

    def test_plan_repeating_a_module_is_rejected(self):
        self.plan[1]["modules"].append(self.plan[0]["modules"][0])
        with self.assertRaises(GateError):
            verify(self.plan, self.results, "success", "success")

    def test_malformed_pytest_report_is_rejected(self):
        self.assertEqual(read_nodes({"nodes": NODES, "skipped": []}), NODES)
        for report in (
            {"nodes": dict.fromkeys(NODES), "skipped": []},
            {"nodes": NODES, "skipped": None},
            {"nodes": NODES, "skipped": [42]},
        ):
            with self.subTest(report=report), self.assertRaises(GateError):
                read_nodes(report)

    def test_skipped_pytest_node_rejects_the_receipt(self):
        with self.assertRaisesRegex(GateError, "Pytest skipped"):
            read_nodes({"nodes": NODES, "skipped": [NODES[-1]]})

    def test_skip_during_real_collection_rejects_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_kept.py").write_text("def test_kept(): pass\n", encoding="utf-8")
            (root / "test_skipped.py").write_text(
                'import pytest\npytest.importorskip("ci_probe_missing_module_8e729b")\n',
                encoding="utf-8",
            )
            output = root / "collection.json"
            env = dict(
                os.environ,
                MAKB_FAST_REPORT=str(output),
                PYTHONPATH=str(Path(__file__).resolve().parent),
            )
            result = subprocess.run(
                [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q", "-p", "fast_ci"],
                cwd=root, env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("test_kept.py::test_kept", result.stdout)
            with self.assertRaisesRegex(GateError, "test_skipped.py"):
                read_nodes(json.loads(output.read_text(encoding="utf-8")))
