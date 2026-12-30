"""显式执行真实四服务的分组探索与资产回读，按题保留端到端和分段计时。"""

from decimal import Decimal
from time import perf_counter

import pytest

from tests.spec07_production_locks import Lab, lab  # noqa: F401
from tests.spec07_samples import Samples
from tests.test_spec07_exploration_protected import (
    MARGIN,
    PLAN,
    QUERY,
    RECEIVABLE,
    RECEIVABLE_QUESTION,
    metrics,
)
from tests.test_spec07_huaxing import ASSETS, QUESTION
from tests.test_system_contract import assert_status

READBACK = (.6, .8, 1.)


@pytest.mark.parametrize(("name", "question"), [
    ("cash", RECEIVABLE_QUESTION),
    ("margin", "请按合同收入查 SO-001 的毛利和依据。"),
    ("mixed", QUESTION),
])
def test_exploration_groups(lab: Lab, name: str, question: str) -> None:  # noqa: F811
    seed = lab.seed()
    chair = lab.as_role(seed, "老板")
    reference = lab.client.post(MARGIN, headers=chair, json={"order_no": "SO-001", "basis": "contract"})
    assert_status(reference, 200)
    (original,) = reference.json()["items"]
    contract_margin = Decimal(original["revenue"]) - sum(
        Decimal(original[code]) for code in ("cost", "expedite", "discount")
    )
    form = {"question": question, "business_date": seed["business_date"],
            "space_id": seed["knowledge_space_id"]}
    series = Samples(lab.folder, f"explore-{name}", {
        "plan": (1, 2, 3), "analysis": (2, 2.5, 3) if name != "mixed" else (8, 12, 15),
        "answer": (8, 12, 15), "guide": READBACK, "monitor": READBACK,
    }, smoke=lab.smoke)
    for index in range(series.count):
        with series.trial(index) as sample:
            started = perf_counter()
            plan = lab.client.post(PLAN, headers=chair, json=form)
            assert_status(plan, 200)
            planned = plan.json()
            assert planned["plan"] and planned["follow_up"]
            approved = perf_counter()
            sample["plan"] = approved - started
            result = lab.client.post(QUERY, headers=chair, json={**form, "follow_up": planned["follow_up"]})
            assert_status(result, 200)
            body = result.json()
            values = metrics(body)
            ended = perf_counter()
            sample.update(analysis=ended - approved, answer=ended - started, workspace=seed["workspace"]["id"])
            assert body["status"] in {"ok", "partial"} and body["evidence"]
            if name == "cash":
                assert values[RECEIVABLE] == Decimal("180000.01")
            elif name == "margin":
                assert values["margin"] == contract_margin
            else:
                assert values["margin_change"] == -45000 and "加急" in body["answer"]
                assert body["draft"]["order_no"] == "HX-SO-CASH-A"
                assert any(item.get("document_id") == seed["document_ids"]["penalty"]
                           and "万分之五" in item["excerpt"] and item["page_no"] > 0 and len(item["bbox"]) == 4
                           for item in body["evidence"])
            for kind in ("guide", "monitor"):
                title = f"经营核验-{name}-{kind}-{index}"
                submitted = perf_counter()
                saved = lab.client.post(ASSETS, headers=chair, json={
                    "kind": kind, "title": title, "follow_up": body["follow_up"],
                })
                assert_status(saved, 201)
                identifier = saved.json()["id"]
                path = f"{ASSETS}/{identifier}"
                asset = lab.get(path, chair)
                assert asset["title"] == title and asset["kind"] == kind
                sample[kind] = perf_counter() - submitted
                sample[kind + "_id"] = identifier
    series.check()
