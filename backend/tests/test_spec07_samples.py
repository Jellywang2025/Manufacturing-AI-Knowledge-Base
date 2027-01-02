"""单笔硬上限在当前采样退出时检查，失败记录和原分母保留。"""

import json
from pathlib import Path

import pytest

from tests.spec07_samples import SAMPLES, WARM, Samples


def test_first_overrun_stops_before_the_next_request(tmp_path: Path) -> None:
    group = Samples(tmp_path, "actions", {"page": (.8, .95, 1.)}, smoke=False)
    assert group.count == WARM + SAMPLES == 105
    issued = []
    with pytest.raises(AssertionError, match="page"):
        for index in range(group.count):
            with group.trial(index) as sample:
                issued.append(index)
                sample["page"] = 4.5768705
    assert issued == list(range(WARM + 1))
    rows = [json.loads(line) for line in group.path.read_text(encoding="utf-8").splitlines()]
    assert all(row["warm"] and row["ok"] for row in rows[:WARM])
    assert rows[-1] == {"index": WARM, "warm": False, "page": 4.5768705, "ok": False, "error": "AssertionError"}


def test_hard_limit_is_inclusive_and_percentiles_still_apply(tmp_path: Path) -> None:
    group = Samples(tmp_path, "inclusive", {"page": (.8, .95, 1.)}, smoke=False)
    for index in range(group.count):
        with group.trial(index) as sample:
            sample["page"] = 1.
    assert len(group.values["page"]) == SAMPLES
    with pytest.raises(AssertionError, match="page"):
        group.check()
