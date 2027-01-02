"""取证规则的轻量反例，无浏览器、数据库或网络。"""

import json
import shutil
import subprocess

import pytest

from tests.spec07_ledger_chrome import ledger_groups
from tests.spec07_ledger_chrome_driver import DRIVER
from tests.spec07_ledger_chrome_probe import PROBE
from tests.spec07_samples import SAMPLES, WARM

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="轻量 Chrome 探针需要 Node")


@requires_node
@pytest.mark.parametrize(("expression", "expected"), [
    ('sameRequest("runs", new URLSearchParams("q=&status=completed&limit=20&offset=0"), group)', True),
    ('sameRequest("runs", new URLSearchParams("status=completed&limit=20&offset=0"), group)', False),
    ('sameRequest("runs", new URLSearchParams("q=&q=&status=completed&limit=20&offset=0"), group)', False),
    ('sameRequest("compensations", new URLSearchParams("q=&status=completed&limit=20&offset=0"), group)', False),
    ('newCommit("runs:0", "runs:0", false, 90, 95)', False),
    ('newCommit("runs:1", "runs:0", true, 90, 95)', False),
    ('newCommit("runs:1", "runs:0", false, 96, 95)', False),
    ('newCommit("runs:1", "runs:0", false, 90, 95)', True),
    ('fromCommit([{stamp: "runs:1"}, {stamp: "runs:0"}], "runs:1")', False),
    ('fromCommit([{stamp: "runs:1"}, {stamp: "runs:1"}], "runs:1")', True),
    ('timingFailure(2, 650, 680)', 'duplicate-request'),
    ('timingFailure(1, 650, 5000.01)', 'hard-limit'),
    ('timingFailure(1, 5001, null)', 'hard-limit'),
    ('timingFailure(1, 650, 5000)', None),
    ('timingFailure(1, 650, null)', 'timing-incomplete'),
    ('ledgerHeaderFailure("warehouse", 35, 43.25)', None),
    ('ledgerHeaderFailure("warehouse", 36, 43.25)', 'ledger-headers'),
    ('ledgerHeaderFailure("warehouse", 0, 43.25)', 'ledger-headers'),
    ('ledgerHeaderFailure("warehouse", 4, null)', 'ledger-headers'),
    ('ledgerHeaderFailure(null, 4, 43.25)', 'ledger-source'),
    ('quantiles(Array.from({length: 100}, (_, i) => ({ms: 100 - i})), "ms")', {"p95": 95, "p99": 99, "max": 100}),
    ('exceeds({p95: 2000, p99: 3000, max: 5000})', False),
    ('exceeds({p95: 2000.01, p99: 3000, max: 5000})', True),
    ('exceeds({p95: 2000, p99: 3000.01, max: 5000})', True),
    ('exceeds({p95: 2000, p99: 3000, max: 5000.01})', True),
])
def test_evidence_rules(expression: str, expected: object) -> None:
    script = PROBE + '\nconst group = {route: "runs", status: "completed", q: "", offset: 0};\n'
    script += f"process.stdout.write(JSON.stringify({expression}));"
    run = subprocess.run(["node", "--eval", script], capture_output=True, check=True, timeout=10)
    assert json.loads(run.stdout) == expected


@requires_node
def test_probe_preserves_fetch_and_json_promises() -> None:
    script = PROBE + r"""
const assert = require('node:assert/strict');
globalThis.document = { querySelector: () => null };
globalThis.MutationObserver = class { observe() {} };
globalThis.location = new URL('http://127.0.0.1:8080');
const data = { status: 200, headers: new Headers({
  'X-Ledger-Source': 'warehouse', 'X-Ledger-Sql-Count': '4', 'Server-Timing': 'ledger;dur=43.25',
}) };
const fetchResult = Promise.resolve(data);
const body = { items: [], total: 0, limit: 20, offset: 0 };
const jsonResult = Promise.resolve(body);
globalThis.window = { fetch: () => fetchResult };
Response.prototype.json = () => jsonResult;
installProbe();
const group = { route: 'runs', status: 'completed', offset: 0, q: '' };
assert(window.ledgerEvidence.arm({ group, transition: 'login', workspace: 7 }));
const actual = window.fetch('/api/v1/external-actions/runs?q=&status=completed&offset=0&limit=20', {
  headers: { 'X-Workspace-Id': '7', Authorization: 'present-in-test' },
});
assert.equal(actual, fetchResult);
actual.then(async response => {
  assert.equal(response, data);
  assert.equal(Response.prototype.json.call(response), jsonResult);
  const evidence = await window.ledgerEvidence.close(19, false);
  assert.equal(evidence.failure, 'wrong-page');
  assert.equal(evidence.attempts, 1);
  assert.equal(evidence.total, 0);
  assert.equal(evidence.source, 'warehouse');
  assert.equal(evidence.sql_count, 4);
  assert.equal(evidence.server_ms, 43.25);
});
"""
    result = subprocess.run(["node", "--eval", script], capture_output=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@requires_node
def test_node_driver_syntax_without_starting_chrome() -> None:
    subprocess.run(["node", "--check"], input=PROBE + DRIVER, text=True, capture_output=True,
                   check=True, timeout=10)


def test_formal_group_contract() -> None:
    assert (WARM, SAMPLES) == (5, 100)
    groups = ledger_groups()
    assert [(row["route"], row["status"], row["q"], row["offset"], row["transition"]) for row in groups] == [
        ("runs", "completed", "", 0, "login"),
        ("runs", "completed", "", 50_000, "jump"),
        ("runs", "completed", "SA-S1-LOAD-", 0, "filter"),
        ("compensations", "compensation", "", 0, "tab"),
        ("compensations", "compensation", "", 50_000, "jump"),
        ("compensations", "compensation", "SA-S1-LOAD-", 0, "filter"),
    ]
