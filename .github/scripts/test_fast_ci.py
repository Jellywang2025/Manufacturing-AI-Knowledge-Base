import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fast_ci import GateError, fingerprint, plan, read_nodes, verify

SECOND = 10**9
START = 1_790_000_000 * SECOND
NODES = [
    "tests/test_mcp_enterprise_lifecycle.py::test_scope",
    "tests/test_scan_review_lifecycle.py::test_image",
    "tests/test_analytics_playbook_boundaries.py::test_rollup",
    "tests/test_new.py::test_added[甲]",
    "tests/test_new.py::test_added[乙]",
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
                "end_ns": START + (160 + index * 10) * SECOND,
            }

    def test_modules_stay_together_and_new_cases_are_included(self):
        groups = [module for shard in self.plan for module in shard["modules"]]
        self.assertEqual(len(groups), len(set(groups)))
        self.assertIn("tests/test_new.py", groups)
        self.assertEqual(sum(shard["count"] for shard in self.plan), len(NODES))
        self.assertEqual(self.plan, plan(list(reversed(NODES))))
        self.assertEqual(verify(self.plan, self.results, "success", "success"), 180 * SECOND)

    def test_cross_shard_delay_breaks_gate_even_when_each_shard_fits(self):
        self.results["shard_2"]["end_ns"] += 1
        with self.assertRaisesRegex(GateError, "exceeds 180"):
            verify(self.plan, self.results, "success", "success")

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
        del self.results["shard_0"]
        with self.assertRaises(GateError):
            verify(self.plan, self.results, "success", "success")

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
