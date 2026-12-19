import unittest

from fast_ci import GateError, fingerprint, plan, verify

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
