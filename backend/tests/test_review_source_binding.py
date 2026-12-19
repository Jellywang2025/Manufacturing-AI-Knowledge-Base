"""快校原文归属通过公开资料复核入口验证。"""

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    ReviewCase,
    decide,
    formal,
    line,
    published_library,
    recognize,
    review_case,
    review_items,
)
from test_system_contract import assert_status

__all__ = ["published_library", "review_case"]


@pytest.mark.parametrize(
    "wrong_field",
    [
        "delivery_date",
        "spare_quantity",
        "spare_unit_price",
        "same_box_other_page",
        "whole_page",
        "label_only",
        "label_delimiter",
    ],
)
@pytest.mark.recognized_review_input
def test_amount_rejects_unrelated_boxes_and_rolls_back_batch(
    review_case: ReviewCase, wrong_field: str
) -> None:
    case = review_case
    recognize(case)
    before = formal(case)
    items = review_items(case)
    logs = case.get("calibration-logs")
    total = items["contract_total"]
    if wrong_field == "whole_page":
        wrong_box = {**total["evidence"][0], "bbox": [0, 0, 1, 1]}
    elif wrong_field == "same_box_other_page":
        wrong_box = {**total["evidence"][0], "page_no": 3}
    elif wrong_field in {"label_only", "label_delimiter"}:
        original = total["evidence"][0]
        x1, y1, x2, y2 = original["bbox"]
        left, right = (0, 1 / 3) if wrong_field == "label_only" else (0.57, 0.595)
        wrong_box = {**original, "bbox": [x1 + left * (x2 - x1), y1, x1 + right * (x2 - x1), y2]}
    else:
        wrong_box = items[wrong_field]["evidence"][0]

    response = decide(
        case,
        [
            {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
            {
                "item_id": total["id"],
                "action": "CORRECT",
                "value": "180000",
                "revision": total["revision"],
                "source": {**wrong_box, "text": "合同总金额：18万元"},
            },
        ],
    )
    assert_status(response, 422)
    assert formal(case) == before
    assert review_items(case) == items
    assert case.get("calibration-logs") == logs


@pytest.mark.recognized_review_input
def test_amount_accepts_a_value_only_box_despite_old_machine_reading(
    review_case: ReviewCase,
) -> None:
    case = review_case
    pages = recognize(case)
    old = formal(case)["contract_total"]
    assert old["value"] == "780000"
    items = review_items(case)
    observed = items["contract_total"]["evidence"][0]
    x1, y1, x2, y2 = observed["bbox"]
    selected = {
        "page_no": 2,
        "bbox": [(x1 + x2) / 2, y1 - 0.003, x2 + 0.006, y2 + 0.004],
        "text": "18万元",
    }
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": items["contract_total"]["id"],
                    "action": "CORRECT",
                    "value": "180000",
                    "source": selected,
                },
                {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
                {"item_id": items["spare_unit_price"]["id"], "action": "KEEP_PENDING"},
            ],
        ),
        204,
    )

    after = formal(case)
    total = after["contract_total"]
    assert total["value"] == "180000"
    assert len(total["evidence"]) == 1
    approved = total["evidence"][0]
    assert approved["manual"] is True
    assert {name: approved[name] for name in selected} == selected
    assert observed in total["context"]
    assert observed in pages[2]["lines"]
    assert after["advance_payment"]["value"] == "54000.00"
    assert "spare_unit_price" not in after
    assert "spare_subtotal" not in after
    assert review_items(case)["spare_unit_price"]["reason"] == "人工保留待核对"
    previous = case.get(f"formal-evidence/{old['id']}")
    assert isinstance(previous, dict)
    assert previous["value"] == "780000"
    assert previous["evidence"] == [observed]
    assert previous["replacement"] == total

    logs = case.get("calibration-logs")
    assert isinstance(logs, list)
    changes = {entry["field"]: entry["actor_kind"] for entry in logs}
    assert changes["contract_total"] == "HUMAN"
    assert changes["advance_payment"] == "SYSTEM"


@pytest.mark.parametrize(
    ("neighbor", "expected"),
    [
        ("78万元", 204),
        ("2031年4月18日", 422),
        ("交货日期：2031-04-18", 422),
        ("2台", 422),
        ("备件单价：9万元", 422),
    ],
)
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_label_and_separate_value_must_belong_to_the_same_field(
    review_case: ReviewCase, neighbor: str, expected: int
) -> None:
    case = review_case
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)
    value_cell = line(neighbor, 188, 478)

    class SplitRecognition:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 2:
                return lines
            return [
                *(observed for observed in lines if observed["text"] != "合同总金额：78万元"),
                line("合同总金额：", 48, 478),
                value_cell,
            ]

    app.state.ocr_provider = SplitRecognition()
    recognize(case, force=True)
    total = review_items(case)["contract_total"]
    # 仅勾住标签也不构成这个分框字段的金额依据。
    correction = {"item_id": total["id"], "action": "CORRECT", "value": "180000"}
    assert_status(
        decide(case, [{**correction, "source": {**total["evidence"][0], "text": "18万元"}}]),
        422,
    )
    assert_status(
        decide(case, [{**correction, "source": {**value_cell, "page_no": 2, "text": "18万元"}}]),
        expected,
    )
    if expected == 204:
        assert formal(case)["contract_total"]["value"] == "180000"
    else:
        assert "contract_total" not in formal(case)


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("2031-04-18", 422),
        ("2031.04.18", 422),
        ("2台", 422),
        ("78万元      交货日期：2031-04-18", 422),
        ("██万元", 204),
    ],
)
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_single_scan_line_must_have_a_value_region_for_the_amount(
    review_case: ReviewCase, tail: str, expected: int
) -> None:
    case = review_case
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MixedLineRecognition:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [
                line("合同总金额：" + tail, 48, 478)
                if item["text"] == "合同总金额：78万元"
                else item
                for item in lines
            ]

    app.state.ocr_provider = MixedLineRecognition()
    recognize(case, force=True)
    total = review_items(case)["contract_total"]
    x1, y1, x2, y2 = total["evidence"][0]["bbox"]
    source = {"page_no": 2, "bbox": [(x1 + x2) / 2, y1, x2, y2], "text": "18万元"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": total["id"],
                    "action": "CORRECT",
                    "value": "180000",
                    "source": source,
                }
            ],
        ),
        expected,
    )
    if expected == 204:
        assert formal(case)["contract_total"]["value"] == "180000"
    else:
        assert "contract_total" not in formal(case)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_separated_stamp_damaged_value_can_be_corrected_from_the_original(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)
    misread = line("5元", 166, 374)

    class StampRecognition:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 3:
                return lines
            return [
                *(observed for observed in lines if observed["text"] != "备件单价：9万元"),
                line("备件单价", 48, 374),
                misread,
            ]

    app.state.ocr_provider = StampRecognition()
    recognize(case, force=True)
    price = review_items(case)["spare_unit_price"]
    assert price["status"] == "PENDING"
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": price["id"],
                    "action": "CORRECT",
                    "value": "60000",
                    "source": {**misread, "page_no": 3, "text": "6万元"},
                }
            ],
        ),
        204,
    )
    evidence = formal(case)
    assert evidence["spare_unit_price"]["value"] == "60000"
    assert [line["text"] for line in evidence["spare_unit_price"]["context"]] == ["备件单价", "5元"]
    assert evidence["spare_subtotal"]["value"] == "120000.00"


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_amount_alias_without_a_value_box_stays_pending(review_case: ReviewCase) -> None:
    case = review_case
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MissingAmount:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [
                line("合同总价：", 48, 478) if item["text"] == "合同总金额：78万元" else item
                for item in lines
            ]

    app.state.ocr_provider = MissingAmount()
    recognize(case, force=True)
    total = review_items(case)["contract_total"]
    source = {**total["evidence"][0], "text": "18万元"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": total["id"],
                    "action": "CORRECT",
                    "value": "180000",
                    "source": source,
                }
            ],
        ),
        422,
    )
    assert "contract_total" not in formal(case)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_calibrated_amount_can_be_reconfirmed_if_rescan_misses_it(review_case: ReviewCase) -> None:
    case = review_case
    recognize(case)
    total = review_items(case)["contract_total"]
    source = {**total["evidence"][0], "text": "合同总金额：18万元"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": total["id"],
                    "action": "CORRECT",
                    "value": "180000",
                    "source": source,
                }
            ],
        ),
        204,
    )
    approved = formal(case)["contract_total"]
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MissedAmount:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            return [
                raw
                for raw in case.recognition.recognize_page(original, page_no, engine=engine)
                if raw["text"] != "合同总金额：78万元"
            ]

    app.state.ocr_provider = MissedAmount()
    pages = recognize(case, force=True)
    assert all(raw["text"] != "合同总金额：78万元" for raw in pages[2]["lines"])
    assert formal(case)["contract_total"] == approved
    assert_status(decide(case, [{"item_id": total["id"], "action": "CONFIRM"}]), 204)
    assert formal(case)["contract_total"] == approved


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_machine_percentage_outside_approval_range_can_be_human_calibrated(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MisreadRate:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [
                {**raw, "text": "预付款比例：120%"} if raw["text"] == "预付款比例：20%" else raw
                for raw in lines
            ]

    app.state.ocr_provider = MisreadRate()
    recognize(case, force=True)
    rate = review_items(case)["advance_rate"]
    assert rate["status"] == "PENDING"
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": rate["id"],
                    "action": "CORRECT",
                    "value": "0.30",
                    "source": {**rate["evidence"][0], "text": "预付款比例：30%"},
                }
            ],
        ),
        204,
    )
    after = formal(case)
    assert after["advance_rate"]["value"] == "0.30"
    assert after["advance_payment"]["value"] == "234000.00"
