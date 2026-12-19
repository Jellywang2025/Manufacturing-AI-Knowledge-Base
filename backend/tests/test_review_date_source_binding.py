"""人工日期校准的出处须能从公开资料复核入口回读。"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    DEADLINE,
    DELIVERY_DATE,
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

from app.modules.knowledge.review_models import ReviewFact

__all__ = ["published_library", "review_case"]


def use_date_reread(case: ReviewCase, before_read: Callable[[], None] | None = None) -> list[int]:
    app = case.client.app
    assert isinstance(app, FastAPI)
    calls: list[int] = []

    class DatePageReread:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            assert original == case.recognition.original
            assert engine == "LOCAL_CPU"
            if before_read is not None:
                before_read()
            calls.append(page_no)
            if page_no != 3:
                return case.recognition.recognize_page(original, page_no, engine=engine)
            # 固定 PDF 第 3 页的真实离线 OCR 回执。原页有斜线穿过文字。
            return [
                {
                    "text": "2031年5月7日前供货完毕。",
                    "bbox": [0.08111702, 0.11794355, 0.49601061, 0.14264113],
                    "confidence": 0.99917,
                    "crossed_out": True,
                }
            ]

    app.state.ocr_provider = DatePageReread()
    return calls


pytestmark = pytest.mark.slow  # OCR 页面与全量来源回放


def test_matching_date_box_does_not_support_a_different_day(review_case: ReviewCase) -> None:
    case = review_case
    calls = use_date_reread(case)
    pages = recognize(case, force=True)
    assert any("2031年5月7日前供货完毕" in row["text"] for row in pages[3]["lines"])
    fields = review_items(case)
    deadline = fields["completion_deadline"]
    before = formal(case)
    logs = case.get("calibration-logs")
    source = {
        "page_no": 3,
        "bbox": [0.08011702, 0.11694355, 0.49701061, 0.14364113],
        "text": "2031年5月7日前供货完毕。",
    }
    change = {"item_id": deadline["id"], "action": "CORRECT", "source": source}
    calls.clear()

    wrong = decide(
        case,
        [
            {"item_id": fields["contract_total"]["id"], "action": "CORRECT", "value": "190000"},
            {
                **change,
                "value": "2031-05-08",
                "source": {**source, "text": "2031年5月8日前供货完毕。"},
            },
        ],
    )

    assert_status(wrong, 422)
    assert calls == [3]
    assert formal(case) == before
    assert review_items(case) == fields
    assert case.get("calibration-logs") == logs

    assert_status(decide(case, [{**change, "value": "2031-05-07"}]), 204)
    assert calls == [3]
    approved = formal(case)["completion_deadline"]
    assert approved["value"] == "2031-05-07"
    assert approved["evidence"][0]["manual"]
    assert any(
        "2031年5月7日前供货完毕" in row["text"] and not row["manual"] for row in approved["context"]
    )


@pytest.mark.parametrize(
    "wrong_origin",
    [
        "amount",
        "split_amount",
        "wide_split_amount",
        "equals_split_amount",
        "uncertain_amount",
        "printed_subtotal",
        "formula_subtotal",
        "formula_subtotal_split",
        "formula_subtotal_split_equals",
        "deadline",
        "title",
        "label_only",
    ],
)
def test_wrong_date_source_rejects_the_entire_batch(
    review_case: ReviewCase, wrong_origin: str
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    split_amount = wrong_origin.endswith("split_amount")
    formula_subtotal = wrong_origin.startswith("formula_subtotal")
    split_formula = formula_subtotal and "split" in wrong_origin
    subtotal = wrong_origin == "printed_subtotal" or formula_subtotal
    custom_amount = split_amount or subtotal or wrong_origin == "uncertain_amount"
    amount_left = {"wide_split_amount": 0.51, "formula_subtotal": 0.55}.get(
        wrong_origin, 0.46 if split_amount else 0.10
    )
    amount_box = [0.66, 0.80, 0.88, 0.84] if split_formula else [amount_left, 0.80, 0.70, 0.84]
    if custom_amount:
        label = "合同总金额=" if wrong_origin == "equals_split_amount" else "合同总金额："
        if subtotal:
            label = "备件小计："
        confidence = 0.72 if wrong_origin == "uncertain_amount" else 0.999
        text = label + ("备件数量 × 备件单价 = 18万元。" if formula_subtotal else "18万元。")
        originals = (
            [
                {**line(label, 48, 640), "bbox": [0.10, 0.80, 0.45, 0.84]},
                {**line("18万元", 260, 640), "bbox": amount_box},
            ]
            if split_amount
            else [
                {
                    **line(text, 48, 640, confidence=confidence),
                    "bbox": [0.10, 0.80, 0.70, 0.84],
                }
            ]
        )
        if split_formula:
            printed = "= 18万元。" if wrong_origin.endswith("equals") else "18万元。"
            originals = [
                {
                    **line("备件小计：备件数量 × 备件单价", 48, 640),
                    "bbox": [0.10, 0.80, 0.65, 0.84],
                },
                {**line(printed, 396, 640), "bbox": amount_box},
            ]

        class OtherAmount:
            def recognize_page(self, original: bytes, page_no: int, *, engine: str):
                lines = case.recognition.recognize_page(original, page_no, engine=engine)
                return [*lines, *originals] if page_no == 2 else lines

        app.state.ocr_provider = OtherAmount()
    recognize(case, force=custom_amount)
    fields = review_items(case)
    date = fields["delivery_date"]
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": date["id"],
                    "revision": date["revision"],
                    "action": "CORRECT",
                    "value": "2031-04-18",
                    "source": date["evidence"][0],
                }
            ],
        ),
        204,
    )
    fields = review_items(case)
    old = formal(case)
    logs = case.get("calibration-logs")
    date = fields["delivery_date"]
    if wrong_origin == "amount":
        wrong = fields["contract_total"]["evidence"][0]
    elif custom_amount:
        wrong = {"page_no": 2, "bbox": amount_box}
    elif wrong_origin == "deadline":
        wrong = fields["completion_deadline"]["evidence"][0]
    elif wrong_origin == "title":
        wrong = fields["completion_deadline"]["context"][0]
    else:
        original = date["evidence"][0]
        x1, y1, x2, y2 = original["bbox"]
        wrong = {**original, "bbox": [x1, y1, x1 + (x2 - x1) * 0.24, y2]}

    if custom_amount or wrong_origin in {"amount", "title"}:

        class RereadMislabelsOtherCell:
            def recognize_page(self, original: bytes, page_no: int, *, engine: str):
                assert original == case.recognition.original and page_no == wrong["page_no"]
                return [
                    {
                        **line("乙方应于2031年4月19日交货。", 48, 640),
                        "bbox": wrong["bbox"],
                    }
                ]

        app.state.ocr_provider = RereadMislabelsOtherCell()

    assert_status(
        decide(
            case,
            [
                {"item_id": fields["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
                {
                    "item_id": date["id"],
                    "revision": date["revision"],
                    "action": "CORRECT",
                    "value": "2031-04-19",
                    "source": {**wrong, "text": "2031年4月19日"},
                },
            ],
        ),
        422,
    )
    assert formal(case) == old
    assert case.get("calibration-logs") == logs
    assert review_items(case) == fields


def test_date_reread_cannot_overwrite_a_concurrent_calibration_without_client_revision(
    review_case: ReviewCase,
) -> None:
    case = review_case
    case.recognition.has_deadline_line = False
    recognize(case, force=True)
    fields = review_items(case)
    started, release = Event(), Event()

    def wait_on_original_page() -> None:
        started.set()
        assert release.wait(10), "补读原页期间未释放校准事务"

    use_date_reread(case, wait_on_original_page)
    batch = [
        {"item_id": fields["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
        {
            "item_id": fields["completion_deadline"]["id"],
            "action": "CORRECT",
            "value": "2031-05-07",
            "source": {
                "page_no": 3,
                "bbox": [0.079, 0.117, 0.51, 0.15],
                "text": "2031年5月7日前供货完毕。",
            },
        },
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(decide, case, batch)
        try:
            assert started.wait(10), "未进入日期原页补读"
            assert_status(
                decide(
                    case,
                    [
                        {
                            "item_id": fields["advance_rate"]["id"],
                            "action": "CORRECT",
                            "value": "0.25",
                        }
                    ],
                ),
                204,
            )
        finally:
            release.set()
        assert_status(pending.result(timeout=10), 409)
    after = formal(case)
    assert after["advance_rate"]["value"] == "0.25"
    assert "completion_deadline" not in after


def first_reads_wrong_delivery_date(case: ReviewCase) -> None:
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MisreadDelivery:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            return [
                {**raw, "text": raw["text"].replace("18日", "19日")}
                if raw["text"] == DELIVERY_DATE
                else raw
                for raw in case.recognition.recognize_page(original, page_no, engine=engine)
            ]

    app.state.ocr_provider = MisreadDelivery()
    recognize(case, force=True)
    # 原件第 2 页确为 18 日。只让首读替身报错，补读返回同一原件的正确日期。
    app.state.ocr_provider = case.recognition
    case.recognition.calls.clear()


def test_ocr_misread_date_can_be_corrected_with_the_value_only_box(
    review_case: ReviewCase,
) -> None:
    case = review_case
    first_reads_wrong_delivery_date(case)
    date = review_items(case)["delivery_date"]
    old = formal(case)["delivery_date"]
    machine = old["evidence"][0]
    assert old["value"] == "2031-04-19"
    source = {"page_no": 2, "bbox": [0.30, 0.485, 0.68, 0.527], "text": "2031年4月18日"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": date["id"],
                    "action": "CORRECT",
                    "value": "2031-04-18",
                    "source": source,
                }
            ],
        ),
        204,
    )
    assert case.recognition.calls == [(2, "LOCAL_CPU")]
    current = formal(case)["delivery_date"]
    assert current["value"] == "2031-04-18"
    assert current["evidence"][0]["manual"] is True
    assert {key: current["evidence"][0][key] for key in source} == source
    assert machine in current["context"]
    reference = case.get(f"formal-evidence/{old['id']}")
    assert isinstance(reference, dict)
    assert reference["evidence"] == [machine]
    assert reference["replacement"] == current


@pytest.mark.parametrize(
    "actual",
    [
        "实际到货日期为2031年4月19日。",
        "实际到货日期为  2031年4月19日。",
        "乙方已于2031年4月19日到货。",
        "实际到货日期为2031年4月19日，是否可以付款？",
        "实际到货日期为2031年4月19日，付款已取消。",
        "实际到货日期为2031年4月19日　　付款已取消。",
        "实际到货日期为2031年4月19日    付款 已取消。",
        "付款已取消    实际到货日期为2031年4月19日。",
        "实际到货日期为2031年4月19日    是否可以付款？",
        "更正后实际到货日期为2031年4月19日。",
    ],
)
def test_actual_arrival_has_its_own_date_source(review_case: ReviewCase, actual: str) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)

    class WithActualArrival:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 2:
                return lines
            if actual.startswith("更正后"):
                return [
                    *lines,
                    {**line(actual, 48, 660), "bbox": [0.10, 0.80, 0.50, 0.84]},
                    {
                        **line("原实际到货日期已作废。", 310, 660),
                        "bbox": [0.51, 0.80, 0.74, 0.84],
                    },
                ]
            return [*lines, line(actual, 48, 660)]

    app.state.ocr_provider = WithActualArrival()
    recognize(case, force=True)
    fields = review_items(case)
    source = fields["actual_arrival_date"]["evidence"][0]
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": fields["delivery_date"]["id"],
                    "action": "CORRECT",
                    "value": "2031-04-19",
                    "source": {**source, "text": "2031年4月19日"},
                }
            ],
        ),
        422,
    )
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": fields["actual_arrival_date"]["id"],
                    "action": "CORRECT",
                    "value": "2031-04-19",
                    "source": source,
                }
            ],
        ),
        204,
    )
    assert formal(case)["actual_arrival_date"]["value"] == "2031-04-19"


@pytest.mark.parametrize(
    "actual_text",
    [
        "实际到货时间待确认，付款日期为2031年4月19日。",
        "截至2031年4月19日尚未实际到货。",
        "乙方未于2031年4月19日实际到货。",
        "乙方未 于2031年4月19日实际到货。",
        "乙方否认已于2031年4月19日到货。",
        "乙方于2031年4月19日未完成实际到货。",
        "乙方须于2031年4月19日实际到货。",
        "乙方将于2031年4月19日实际到货。",
        "乙方定于2031年4月19日实际到货。",
        "双方约定  实际到货日期为2031年4月19日。",
        "双方约 定  实际到货日期为2031年4月19日。",
        "乙方是否已于2031年4月19日到货？",
        "如乙方已于2031年4月19日到货，请安排卸货。",
        "除非乙方已于2031年4月19日到货，否则不得卸货。",
        "备注：如乙方已于2031年4月19日到货，请安排卸货。",
        "付款日期为2031年4月20日，如乙方已于2031年4月19日到货，请安排卸货。",
        "仅当甲方认定签收记录属实，才认定乙方已于2031年4月19日到货。",
        "才认定乙方已于2031年4月19日到货。",
        "乙方已于2031年4月19日到货吗。",
        "乙方已于2031年4月19日到货了没有。",
        "乙方已于2031年4月19日到货的说法不实。",
        "乙方已于2031年4月19日到货的话，请安排卸货。",
        "实际到货日期：2031年4月19日待甲方核实。",
        "实际到货日期：2031年4月19日，待甲方核实。",
        "实际到货日期：2031年4月19日，该日期尚待甲方核实。",
        "实际到货日期：2031年4月19日，该日期仍待定。",
        "实际到货日期：2031年4月19日，但该日期仍待定。",
        "实际到货日期：2031年4月19日，该日期仍未确定。",
        "实际到货日期：2031年4月19日，该日期仍需核实。",
        "实际到货日期：2031年4月19日，待定。",
        "实际到货日期：2031年4月19日，是否属实？",
        "实际到货日期：2031年4月19日，对吗？",
        "实际到货日期为2031年4月19日或2031年4月20日。",
        "实际到货日期为2031年4月19日或4月20日。",
        "实际到货日期为2031年4月19日，或2031年4月20日。",
        "实际到货日期为2031年4月19日，付款日期为2031年4月20日；上述两个日期均待双方确认。",
        "实际到货日期为2031年4月19日，实际到货日期已作废。",
        "实际到货日期为2031年4月19日，实际到货 日期已作废。",
        "乙方已于2031年4月19日到货；前述到货日期作废。",
    ],
)
def test_an_actual_arrival_date_requires_a_clause_recording_arrival(
    review_case: ReviewCase, actual_text: str
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)

    class MergedArrival:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 2:
                return lines
            if actual_text.startswith("才认定"):
                return [
                    *lines,
                    {
                        **line("仅当甲方认定签收记录属实，", 48, 600),
                        "bbox": [0.10, 0.75, 0.43, 0.79],
                    },
                    {**line(actual_text, 48, 640), "bbox": [0.10, 0.80, 0.70, 0.84]},
                ]
            return [*lines, line(actual_text, 48, 660)]

    app.state.ocr_provider = MergedArrival()
    recognize(case, force=True)
    arrival = review_items(case)["actual_arrival_date"]
    assert arrival["status"] == "PENDING"
    if actual_text.startswith(("截至", "乙方未 于")):
        # 补读漏掉了原件中已识别出的否定文字。
        actual_text = "乙方已于2031年4月19日到货。"
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": arrival["id"],
                    "action": "CORRECT",
                    "value": "2031-04-19",
                    "source": {**arrival["evidence"][0], "text": "2031年4月19日"},
                }
            ],
        ),
        422,
    )
    assert "actual_arrival_date" not in formal(case)


@pytest.mark.parametrize("gap", ["，", " ", "    "])
@pytest.mark.parametrize("arrival_first", [False, True])
def test_an_actual_arrival_date_uses_its_own_cell_on_a_line_with_two_dates(
    review_case: ReviewCase, gap: str, arrival_first: bool
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    arrival, payment = "实际到货日期为2031年4月19日", "付款日期为2031年4月20日"
    left, right = (arrival, payment) if arrival_first else (payment, arrival)
    both = line(f"{left}{gap}{right}。", 48, 660)

    class WithTwoDates:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, both] if page_no == 2 else lines

    app.state.ocr_provider = WithTwoDates()
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    x1, y1, x2, y2 = item["evidence"][0]["bbox"]
    width = x2 - x1
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-19"}
    first = {"page_no": 2, "bbox": [x1, y1, x1 + width * 0.52, y2], "text": "2031年4月19日"}
    second = {**first, "bbox": [x1 + width * 0.55, y1, x2, y2]}
    good, wrong = (first, second) if arrival_first else (second, first)
    assert_status(decide(case, [{**change, "source": wrong}]), 422)

    class RereadWouldOmitPayment:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            pytest.fail("已选中两个日期原格，无需以补读结果缩小原框的实际覆盖")

    app.state.ocr_provider = RereadWouldOmitPayment()
    assert_status(decide(case, [{**change, "source": {**wrong, "bbox": [x1, y1, x2, y2]}}]), 422)
    assert "actual_arrival_date" not in formal(case)
    assert_status(decide(case, [{**change, "source": good}]), 204)
    assert formal(case)["actual_arrival_date"]["evidence"][0]["bbox"] == good["bbox"]


@pytest.mark.parametrize(
    "raw, field, value, status",
    [
        (
            "付款日期为2031年4月20日 供方已于2031年4月19日到货。",
            "actual_arrival_date",
            "2031-04-19",
            204,
        ),
        (
            "付款日期为2031年4月20日 供 方已于2031年4月19日到货。",
            "actual_arrival_date",
            "2031-04-19",
            204,
        ),
        (
            "约定交货日期：2031年4月18日；2031年5月7日前供货完毕。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "约定交货日期：2031年4月18日　　2031年5月7日前供货完毕。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "首批电机调试合格后，乙方应于交货；2031年5月7日前供货完毕。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "首批电机调试合格后，乙方应于交货　　2031年5月7日前供货完毕。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "首批电机调试合格后，乙方应于交付　　2031年5月7日前供货完毕。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "付款日期为2031年4月20日，约定交货日期：2031年4月18日。",
            "delivery_date",
            "2031-04-18",
            204,
        ),
        (
            "付款日期：　　交货日期：2031年4月20日。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "付款日期为2031年4月20日；前述日期作废。乙方应于2031年4月18日交货。",
            "delivery_date",
            "2031-04-18",
            204,
        ),
        (
            "前述付款日期作废；乙方应于2031年4月18日交货。",
            "delivery_date",
            "2031-04-18",
            204,
        ),
        (
            "本批电机调试合格后，乙方应于2031年4月18日交货；前述付款日期作废。",
            "delivery_date",
            "2031-04-18",
            422,
        ),
        (
            "本批电机调试合格后，乙方应于交货；前述付款日期作废。",
            "delivery_date",
            "2031-04-18",
            422,
        ),
        (
            "乙方应于2031年4月18日交货，以质检通过为前提。",
            "delivery_date",
            "2031-04-18",
            422,
        ),
        (
            "约定到货日期：2031年4月18日；乙方已于2031年4月19日到货；前述约定到货日期作废。",
            "actual_arrival_date",
            "2031-04-19",
            204,
        ),
        (
            "预计到货日期已作废；实际到货日期为2031年4月19日。",
            "actual_arrival_date",
            "2031-04-19",
            204,
        ),
        (
            "截至2031年4月18日尚未到货　　实际到货日期为2031年4月19日。",
            "actual_arrival_date",
            "2031-04-19",
            204,
        ),
        (
            "预计交货日期已作废；乙方应于2031年4月18日交货。",
            "delivery_date",
            "2031-04-18",
            204,
        ),
        (
            "原约定交货日期已作废；乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "原约定交货日期已作废，乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "合同原约定交货日期已作废　　乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "合同原约定交货日期不再适用　　乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "旧合同约定交货日期已作废；乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "原合同约定交货日期已作废；乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "原约定交货日期已作废，只有甲方同意，乙方应于2031年4月20日交货。",
            "delivery_date",
            "2031-04-20",
            422,
        ),
        (
            "约定交货日期：　　2031年4月20日；2031年5月7日前供货完毕。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "约定交货日期：　　2031年4月20日　　2031年5月7日前供货完毕。",
            "delivery_date",
            "2031-04-20",
            204,
        ),
        (
            "乙方应于2031年4月18日交货　　在收到预付款的情况下，2031年5月7日前供货完毕。",
            "delivery_date",
            "2031-04-18",
            204,
        ),
        (
            "约定交货日期：2031年4月18日；2031年5月7日前供货完毕；上述两个日期均待双方确认。",
            "completion_deadline",
            "2031-05-07",
            422,
        ),
        (
            "约定交货日期：2031年4月18日；2031年5月7日前供货完毕，待双方确认。",
            "completion_deadline",
            "2031-05-07",
            422,
        ),
        (
            "2031年5月7日前供货完毕；前述日期作废，以2031年6月7日为准。",
            "completion_deadline",
            "2031-05-07",
            422,
        ),
        (
            "乙方应于2031年4月18日交货；付款日期为2031年4月20日；前述交货日期作废。",
            "delivery_date",
            "2031-04-18",
            422,
        ),
        (
            "乙方应于2031年4月18日到货；付款日期为2031年4月20日；前述到货日期作废。",
            "delivery_date",
            "2031-04-18",
            422,
        ),
        (
            "乙方应于2031年4月18日交货；2031年5月7日前供货完毕；前述交货日期作废。",
            "completion_deadline",
            "2031-05-07",
            204,
        ),
        (
            "乙方应于2031年4月18日交货；2031年5月7日前供货完毕；前述供货截止日作废。",
            "completion_deadline",
            "2031-05-07",
            422,
        ),
    ],
)
def test_a_specific_date_between_two_business_clauses_can_be_corrected(
    review_case: ReviewCase, raw: str, field: str, value: str, status: int
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    if field == "delivery_date":
        recognize(case)
        existing = review_items(case)[field]
        assert_status(decide(case, [{"item_id": existing["id"], "action": "KEEP_PENDING"}]), 204)

    class WithTwoClauses:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if field == "completion_deadline" and page_no == 3:
                return [
                    {**item, "text": raw} if item["text"] == DEADLINE else item for item in lines
                ]
            if field == "delivery_date" and page_no == 2:
                return [
                    {**item, "text": raw} if item["text"] == DELIVERY_DATE else item
                    for item in lines
                ]
            return (
                [*lines, line(raw, 48, 660)]
                if field == "actual_arrival_date" and page_no == 2
                else lines
            )

    app.state.ocr_provider = WithTwoClauses()
    recognize(case, force=True)
    item = review_items(case)[field]
    original = item["evidence"][0]
    x1, y1, x2, y2 = original["bbox"]
    width = x2 - x1
    split = 0.42 if status == 422 or "前述交货日期作废" in raw else 0.51
    box = (
        [x1, y1, x1 + width * 0.44, y2]
        if status == 422 and raw.startswith(("2031", "乙方"))
        else [x1 + width * split, y1, x2, y2]
    )
    if "以质检通过为前提" in raw:
        box = original["bbox"]
    if raw.startswith("乙方应于2031年4月18日交货　　"):
        box = [x1, y1, x1 + width * 0.42, y2]
    if raw.startswith("约定交货日期：　　"):
        box = [x1 + width * 0.29, y1, x1 + width * 0.55, y2]
    source = {
        "page_no": original["page_no"],
        "bbox": box,
        "text": value,
    }
    if "前述日期作废" in raw:
        # 补读即使只读回日期原句，也不得推翻现行原页的作废说明。
        raw = "2031年5月7日前供货完毕。"
    elif "只有甲方同意" in raw:
        raw = "乙方应于2031年4月20日交货。"
    elif status == 422 and (
        "前述交货日期作废" in raw
        or "前述到货日期作废" in raw
        or "以质检通过为前提" in raw
        or raw.startswith("本批电机调试合格后")
    ):
        raw = "乙方应于2031年4月18日交货。"
    assert_status(
        decide(
            case, [{"item_id": item["id"], "action": "CORRECT", "value": value, "source": source}]
        ),
        status,
    )
    result = formal(case)
    if status == 204:
        assert result[field]["value"] == value
    else:
        assert field not in result


@pytest.mark.parametrize(
    "layout",
    [
        "inline",
        "split",
        "label_only",
        "label_connector",
        "arranged_date",
        "same_line_blanks",
        "unpunctuated_blanks",
        "blanks_before_comma",
        "only_comma",
        "next_signing_label",
        "next_signing_label_space",
        "next_signing_label_prefix",
    ],
)
def test_a_date_reread_cannot_reassign_the_selected_payment_cell(
    review_case: ReviewCase, layout: str
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    supplied = line("约定付款日期为2031年4月20日，实际到货日期为2031年4月19日。", 48, 660)
    x1, y1, x2, y2 = supplied["bbox"]
    first_cell = [x1, y1, (x1 + x2) / 2, y2]
    originals = [supplied]
    if layout.startswith("next_signing_label"):
        signing_label = {
            "next_signing_label_space": "签署 日期",
            "next_signing_label_prefix": "合同签署日期",
        }.get(layout, "签署日期")
        originals = [
            {**supplied, "text": f"付款日期为　　　　{signing_label}为2031年4月19日。"},
            line("实际到货日期为2031年4月19日。", 48, 700),
        ]
        first_cell = [x1 + (x2 - x1) * 0.23, y1, x1 + (x2 - x1) * 0.42, y2]
    elif layout.endswith("blanks") or layout in {"blanks_before_comma", "only_comma"}:
        separator = {
            "same_line_blanks": "　　　　；",
            "unpunctuated_blanks": "　　　　",
            "blanks_before_comma": "　　　　，",
            "only_comma": "，",
        }[layout]
        supplied = {
            **supplied,
            "text": f"付款日期为{separator}实际到货日期为2031年4月19日。",
        }
        originals = [supplied]
        left = 0.19 if layout == "only_comma" else 0.23
        first_cell = [x1 + (x2 - x1) * left, y1, x1 + (x2 - x1) * 0.38, y2]
    elif layout != "inline":
        first_cell = [0.33, 0.80, 0.53, 0.84]
        label = {
            "label_connector": "付款日期为",
            "arranged_date": "约定到货日期：",
        }.get(layout, "约定付款日期：")
        originals = [
            {**line(label, 48, 640), "bbox": [0.06, 0.80, 0.31, 0.84]},
            line("乙方已于2031年4月19日到货。", 48, 680),
        ]
        if layout == "split":
            originals.append({**line("2031年4月20日", 205, 640), "bbox": first_cell})

    class PaymentAndArrival:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, *originals] if page_no == 2 else lines

    class RereadMislabelsPayment:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            assert page_no == 2
            return [{**supplied, "bbox": first_cell, "text": "实际到货日期为2031年4月20日。"}]

    app.state.ocr_provider = PaymentAndArrival()
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    app.state.ocr_provider = RereadMislabelsPayment()
    change = {
        "item_id": item["id"],
        "action": "CORRECT",
        "value": "2031-04-20",
        "source": {"page_no": 2, "bbox": first_cell, "text": "2031年4月20日"},
    }
    assert_status(decide(case, [change]), 422)
    assert "actual_arrival_date" not in formal(case)


@pytest.mark.parametrize(
    "field, original, reread, value, status",
    [
        (
            "actual_arrival_date",
            "乙方尚未实际到货。",
            "乙方已于2031年4月19日到货。",
            "2031-04-19",
            422,
        ),
        (
            "actual_arrival_date",
            "才认定乙方已于　　　　到货。",
            "才认定乙方已于2031年4月19日到货。",
            "2031-04-19",
            422,
        ),
        (
            "delivery_date",
            "乙方应于交货，以质检通过为前提。",
            "乙方应于2031年4月18日交货。",
            "2031-04-18",
            422,
        ),
        (
            "delivery_date",
            "若甲方确认　　乙方应于　　交货。",
            "乙方应于2031年4月18日交货。",
            "2031-04-18",
            422,
        ),
        (
            "delivery_date",
            "原约定交货日期已作废；乙方应于　　交货。",
            "乙方应于2031年4月20日交货。",
            "2031-04-20",
            204,
        ),
    ],
)
def test_reread_preserves_a_limitation_when_the_original_date_was_omitted(
    review_case: ReviewCase, field: str, original: str, reread: str, value: str, status: int
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    page_text = reread
    visible = line(original, 48, 660)
    box = visible["bbox"]
    read_box = [0.55, box[1], 0.94, box[3]] if status == 204 else box
    if original.startswith("若甲方确认"):
        read_box = [0.58, box[1], 0.80, box[3]]
    reading_again = False

    class Limitation:
        def recognize_page(self, original_bytes: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original_bytes, page_no, engine=engine)
            if page_no == 2:
                extra = []
                if not reading_again and original.startswith("才认定"):
                    extra.append(
                        {
                            **line("仅当甲方认定签收记录属实，", 48, 600),
                            "bbox": [0.10, box[1] - 0.04, 0.43, box[1] - 0.01],
                        }
                    )
                return [
                    *(item for item in lines if item["text"] != DELIVERY_DATE),
                    *extra,
                    {**line(page_text, 48, 660), "bbox": read_box if reading_again else box},
                ]
            return lines

    app.state.ocr_provider = Limitation()
    recognize(case, force=True)
    item = review_items(case)[field]
    assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
    page_text = original
    recognize(case, force=True)
    item = review_items(case)[field]
    page_text = reread
    reading_again = True
    change = {
        "item_id": item["id"],
        "action": "CORRECT",
        "value": value,
        "source": {"page_no": 2, "bbox": read_box, "text": reread},
    }
    assert_status(decide(case, [change]), status)
    result = formal(case)
    if status == 204:
        assert result[field]["evidence"][0]["bbox"] == read_box
    else:
        assert field not in result


@pytest.mark.parametrize(
    "condition, confidence, day, tail",
    [
        ("本批电机调试合格后", 0.999, "18", ""),
        ("本批电机调试合格后", 0.95, "18", ""),
        ("本批电机调试合格后", 0.999, "?", ""),
        ("本批电机调试合格后", 0.999, "?", "；付款日期为2031年4月20日。"),
        ("本批电机调试合格后", 0.999, "?", "。付款日期为2031年4月20日。"),
        ("本批电机调试合格后", 0.999, "", "。付款日期为2031年4月20日。"),
        ("只有甲方同意，", 0.999, "18", ""),
    ],
)
def test_an_existing_delivery_condition_is_preserved_when_choosing_the_date_box(
    review_case: ReviewCase, condition: str, confidence: float, day: str, tail: str
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    if day in {"", "?"}:
        recognize(case)
        existing = review_items(case)["delivery_date"]
        assert_status(decide(case, [{"item_id": existing["id"], "action": "KEEP_PENDING"}]), 204)
    date_text = f"2031年4月{day}日" if day else ""
    due = f"乙方应于{date_text}交货{tail or '。'}"
    transcript = "乙方应于2031年4月18日交货。"
    preceding = {**line(condition, 30, 320), "bbox": [0.05, 0.40, 0.50, 0.43]}
    value = {**line(due, 30, 352, confidence=confidence), "bbox": [0.05, 0.44, 0.70, 0.47]}

    class WithCondition:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 2:
                return lines
            return [preceding, value, *(item for item in lines if item["text"] != DELIVERY_DATE)]

    app.state.ocr_provider = WithCondition()
    recognize(case, force=True)
    item = review_items(case)["delivery_date"]
    if condition == "本批电机调试合格后":
        assert item["status"] == "PENDING"

    class RereadOmitsCondition:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            return [{**value, "text": transcript}]

    app.state.ocr_provider = RereadOmitsCondition()
    source = {
        "page_no": 2,
        "bbox": [0.13, 0.44, 0.32, 0.47] if tail else value["bbox"],
        "text": transcript,
    }
    before = formal(case)
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-18", "source": source}
    assert_status(decide(case, [change]), 422)
    assert formal(case) == before


@pytest.mark.parametrize("condition_left, status", [(0.05, 204), (0.48, 422)])
def test_condition_alignment_uses_selected_clause_not_the_whole_ocr_line(
    review_case: ReviewCase, condition_left: float, status: int
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    recognize(case)
    item = review_items(case)["delivery_date"]
    assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
    previous = {**line("本批电机调试合格后", 30, 320), "bbox": [condition_left, 0.40, 0.86, 0.43]}
    mixed = {
        **line("付款日期为2031年4月20日。乙方应于2031年4月?日交货。", 30, 352),
        "bbox": [0.05, 0.44, 0.92, 0.47],
    }

    class WithSeparateFields:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            originals = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no != 2:
                return originals
            return [previous, mixed, *(line for line in originals if line["text"] != DELIVERY_DATE)]

    app.state.ocr_provider = WithSeparateFields()
    recognize(case, force=True)
    # 同一选区首读缺一个日数字，补读读回冻结合成件的 18 日。
    mixed = {**mixed, "text": "付款日期为2031年4月20日。乙方应于2031年4月18日交货。"}
    source = {"page_no": 2, "bbox": [0.62, 0.44, 0.81, 0.47], "text": "2031年4月18日"}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-18", "source": source}
    assert_status(decide(case, [change]), status)
    result = formal(case)
    if status == 204:
        assert result["delivery_date"]["value"] == "2031-04-18"
    else:
        assert "delivery_date" not in result


def test_an_independent_delivery_date_does_not_inherit_another_origins_condition(
    review_case: ReviewCase,
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    preceding = {**line("本批电机调试合格后", 30, 320), "bbox": [0.05, 0.40, 0.50, 0.43]}
    conditional = {**line(DELIVERY_DATE, 30, 352), "bbox": [0.05, 0.44, 0.70, 0.47]}
    independent = line("乙方应于2031年4月20日交货。", 30, 650)

    class WithIndependentDate:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, preceding, conditional, independent] if page_no == 2 else lines

    app.state.ocr_provider = WithIndependentDate()
    recognize(case, force=True)
    item = review_items(case)["delivery_date"]
    assert item["status"] == "PENDING"
    source = {"page_no": 2, "bbox": independent["bbox"], "text": independent["text"]}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-20", "source": source}
    assert_status(decide(case, [change]), 204)
    assert formal(case)["delivery_date"]["value"] == "2031-04-20"


def test_full_width_ocr_does_not_shift_the_date_into_the_payment_box(
    review_case: ReviewCase,
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    paid, received = "２０３１年４月２０日", "２０３１年４月１９日"
    text = (
        "批号：" + "Ａ" * 39 + f"，付款日期为{paid}，实际到货日期为{received}，"
        "仓库收到货物后将逐一登记设备型号及包装箱号并把完整的装箱清单交仓库经办人复核。"
    )

    class WithFullWidthDates:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            raw = {**line(text, 30, 660), "bbox": [0.05, 0.82, 0.95, 0.86]}
            return [*lines, raw] if page_no == 2 else lines

    app.state.ocr_provider = WithFullWidthDates()
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-19"}
    for printed_date, expected_status in [(paid, 422), (received, 204)]:
        start = text.index(printed_date)
        left = 0.05 + 0.90 * start / len(text)
        right = 0.05 + 0.90 * (start + len(printed_date)) / len(text)
        source = {"page_no": 2, "bbox": [left, 0.82, right, 0.86], "text": "2031年4月19日"}
        if printed_date == received:
            payment_transcript = {**source, "text": "2031年4月20日"}
            assert_status(
                decide(case, [{**change, "value": "2031-04-20", "source": payment_transcript}]), 422
            )
        assert_status(decide(case, [{**change, "source": source}]), expected_status)
    assert formal(case)["actual_arrival_date"]["value"] == "2031-04-19"


@pytest.mark.parametrize("omit_arrival", [False, True])
def test_a_box_also_covering_a_neighboring_payment_date_requires_a_smaller_selection(
    review_case: ReviewCase, omit_arrival: bool
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    arrival = {**line("实际到货日期为2031年4月19日。", 60, 640), "bbox": [0.10, 0.80, 0.72, 0.85]}
    payment = {**line("付款日期为2031年4月20日。", 60, 680), "bbox": [0.10, 0.85, 0.68, 0.87]}

    class WithNeighboringDate:
        def __init__(self, additions: list[dict]) -> None:
            self.additions = additions

        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, *self.additions] if page_no == 2 else lines

    app.state.ocr_provider = WithNeighboringDate([arrival, payment])
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    if omit_arrival:
        assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
        app.state.ocr_provider = WithNeighboringDate([payment])
        recognize(case, force=True)
        app.state.ocr_provider = WithNeighboringDate([arrival])
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-19"}
    source = {"page_no": 2, "bbox": arrival["bbox"], "text": "2031年4月19日"}
    both = {**source, "bbox": [0.10, 0.80, 0.72, 0.87]}
    assert_status(decide(case, [{**change, "source": both}]), 422)
    assert "actual_arrival_date" not in formal(case)
    assert_status(decide(case, [{**change, "source": source}]), 204)
    assert formal(case)["actual_arrival_date"]["value"] == "2031-04-19"


@pytest.mark.parametrize("heading, status", [("收货记录：", 204), ("待核实：", 422)])
def test_actual_arrival_value_cell_retains_the_context_of_a_joined_label(
    review_case: ReviewCase, heading: str, status: int
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    label = {**line(heading, 60, 660), "bbox": [0.10, 0.82, 0.25, 0.86]}
    value = {**line("乙方已于2031年4月19日到货。", 162, 660), "bbox": [0.27, 0.82, 0.90, 0.86]}

    class WithSeparateLabel:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, label, value] if page_no == 2 else lines

    app.state.ocr_provider = WithSeparateLabel()
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    source = {"page_no": 2, "bbox": [0.43, 0.82, 0.81, 0.86], "text": "2031年4月19日"}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-19", "source": source}
    assert_status(decide(case, [change]), status)
    result = formal(case)
    if status == 204:
        approved = result["actual_arrival_date"]
        assert approved["evidence"][0]["bbox"] == source["bbox"]
        assert any(line["text"] == label["text"] for line in approved["context"])
    else:
        assert "actual_arrival_date" not in result


def test_a_scratched_date_character_can_be_corrected_in_the_known_deadline_box(
    review_case: ReviewCase,
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)

    class DamagedDeadline:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            return [
                {**raw, "text": "2031年5月?日前供货完毕。"} if raw["text"] == DEADLINE else raw
                for raw in case.recognition.recognize_page(original, page_no, engine=engine)
            ]

    app.state.ocr_provider = DamagedDeadline()
    recognize(case, force=True)
    deadline = review_items(case)["completion_deadline"]
    assert deadline["status"] == "PENDING"
    calls = use_date_reread(case)
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": deadline["id"],
                    "action": "CORRECT",
                    "value": "2031-05-07",
                    "source": {**deadline["evidence"][0], "text": "2031年5月7日前供货完毕。"},
                }
            ],
        ),
        204,
    )
    approved = formal(case)["completion_deadline"]
    assert approved["value"] == "2031-05-07"
    assert deadline["evidence"][0] in approved["context"]
    assert calls == [3]


def test_missing_date_requires_readback_from_the_selected_original_page(
    review_case: ReviewCase,
) -> None:
    case = review_case
    case.recognition.has_deadline_line = False
    recognize(case, force=True)
    fields = review_items(case)
    deadline = fields["completion_deadline"]
    before = formal(case)
    before_logs = case.get("calibration-logs")
    assert not deadline["evidence"]
    reread = use_date_reread(case)
    correct_box = {
        "page_no": 3,
        "bbox": [0.079, 0.117, 0.51, 0.15],
        "text": "2031年5月7日前供货完毕。",
    }
    change = {"item_id": deadline["id"], "action": "CORRECT", "value": "2031-05-07"}
    assert_status(decide(case, [{**change, "source": correct_box}], actor=case.reader), 403, 404)
    assert reread == []
    for source in (
        {**fields["contract_total"]["evidence"][0], "text": correct_box["text"]},
        {**deadline["context"][0], "text": correct_box["text"]},
        {**correct_box, "page_no": 2},
    ):
        assert_status(decide(case, [{**change, "source": source}]), 422)
    wrong_value = {
        **change,
        "value": "2031-05-08",
        "source": {**correct_box, "text": "2031年5月8日"},
    }
    assert_status(
        decide(
            case,
            [
                {"item_id": fields["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
                wrong_value,
            ],
        ),
        422,
    )
    assert formal(case) == before
    assert case.get("calibration-logs") == before_logs
    assert review_items(case) == fields
    assert_status(decide(case, [{**change, "source": correct_box}]), 204)
    approved = formal(case)["completion_deadline"]
    assert approved["value"] == "2031-05-07"
    assert approved["evidence"][0]["text"] == correct_box["text"]
    assert approved["evidence"][0]["manual"] is True
    assert approved["context"][0]["page_no"] == 2
    assert any(item["page_no"] == 3 and item["crossed_out"] for item in approved["context"])
    assert reread == [2, 2, 2, 3, 3]


def test_verified_reread_remains_a_date_origin_after_leaving_it_pending(
    review_case: ReviewCase,
) -> None:
    case = review_case
    case.recognition.has_deadline_line = False
    recognize(case, force=True)
    deadline = review_items(case)["completion_deadline"]
    reread = use_date_reread(case)
    change = {"item_id": deadline["id"], "action": "CORRECT", "value": "2031-05-07"}
    source = {
        "page_no": 3,
        "bbox": [0.079, 0.117, 0.51, 0.15],
        "text": "2031年5月7日前供货完毕。",
    }
    assert_status(decide(case, [{**change, "source": source}]), 204)
    assert_status(decide(case, [{"item_id": deadline["id"], "action": "KEEP_PENDING"}]), 204)
    assert "completion_deadline" not in formal(case)
    assert_status(decide(case, [{**change, "value": "2031-05-08"}]), 422)
    assert_status(decide(case, [change]), 204)
    assert formal(case)["completion_deadline"]["value"] == "2031-05-07"
    assert reread == [3]


def test_deadline_reread_can_recover_a_date_missing_from_the_known_line(
    review_case: ReviewCase,
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)

    class DeadlineWithoutDate:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            return [
                {**raw, "text": "供货完毕。"} if raw["text"] == DEADLINE else raw
                for raw in case.recognition.recognize_page(original, page_no, engine=engine)
            ]

    app.state.ocr_provider = DeadlineWithoutDate()
    recognize(case, force=True)
    deadline = review_items(case)["completion_deadline"]
    assert deadline["status"] == "PENDING"
    assert deadline["evidence"][0]["text"] == "供货完毕。"
    reread = use_date_reread(case)
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": deadline["id"],
                    "action": "CORRECT",
                    "value": "2031-05-07",
                    "source": {
                        "page_no": 3,
                        "bbox": [0.079, 0.117, 0.51, 0.15],
                        "text": "2031年5月7日前供货完毕。",
                    },
                }
            ],
        ),
        204,
    )
    assert reread == [3]
    assert formal(case)["completion_deadline"]["value"] == "2031-05-07"


def test_reread_follows_the_independent_clause_when_both_date_cells_were_omitted(
    review_case: ReviewCase,
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    original = "首批电机调试合格后，乙方应于交货；　　　　前供货完毕。"
    transcript = "2031年5月7日前供货完毕。"
    original_box = [0.08, 0.12, 0.92, 0.15]
    date_box = [0.66, 0.12, 0.84, 0.15]
    raw = {**line(original, 48, 92), "bbox": original_box}

    class MissingCells:
        def recognize_page(self, original_bytes: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original_bytes, page_no, engine=engine)
            return [raw if item["text"] == DEADLINE else item for item in lines]

    app.state.ocr_provider = MissingCells()
    recognize(case, force=True)
    item = review_items(case)["completion_deadline"]
    assert item["status"] == "PENDING"

    class IndependentDeadline:
        def recognize_page(self, original_bytes: bytes, page_no: int, *, engine: str):
            assert page_no == 3
            return [{**raw, "text": transcript, "bbox": [0.66, 0.12, 0.92, 0.15]}]

    app.state.ocr_provider = IndependentDeadline()
    source = {"page_no": 3, "bbox": date_box, "text": transcript}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-05-07", "source": source}
    assert_status(decide(case, [change]), 204)
    assert formal(case)["completion_deadline"]["evidence"][0]["bbox"] == date_box


@pytest.mark.parametrize(
    "fresh, box",
    [
        ("实际到货日期为2031年4月19日，付款日期为2031年4月20日。", (0.10, 0.82, 0.90, 0.86)),
        ("付款日期为2031年4月20日。", (0.36, 0.832, 0.49, 0.848)),
        ("实际到货日期待定。", (0.10, 0.82, 0.51, 0.86)),
        ("实际到货日期作废。", (0.10, 0.82, 0.51, 0.86)),
        ("实际到货日期作废。", (0.10, 0.82, 0.30, 0.86)),
        ("实际到货日期作废。", (0.51, 0.82, 0.74, 0.86)),
        ("原实际到货日期已作废。", (0.51, 0.82, 0.74, 0.86)),
        ("约定付款日期：", (0.10, 0.82, 0.28, 0.86)),
        ("预计到货日期：", (0.10, 0.82, 0.28, 0.86)),
        ("付款日期为　　　　实际到货日期为2031年4月19日。", (0.10, 0.82, 0.96, 0.86)),
    ],
)
def test_a_saved_date_cannot_override_a_contradictory_current_recognition(
    review_case: ReviewCase, fresh: str, box: tuple[float, float, float, float]
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)

    class ArrivalPage:
        def __init__(self, text: str, box: tuple[float, float, float, float]) -> None:
            self.arrival = {**line(text, 60, 660), "bbox": box}

        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*lines, self.arrival] if page_no == 2 else lines

    app.state.ocr_provider = ArrivalPage("实际到货日期为2031年4月20日。", (0.10, 0.82, 0.51, 0.86))
    recognize(case, force=True)
    item = review_items(case)["actual_arrival_date"]
    source = {"page_no": 2, "bbox": [0.31, 0.82, 0.50, 0.86], "text": "2031年4月20日"}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-20"}
    assert_status(decide(case, [{**change, "source": source}]), 204)
    old = formal(case)["actual_arrival_date"]

    app.state.ocr_provider = ArrivalPage(fresh, box)
    recognize(case, force=True)
    assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
    if "作废" in fresh or fresh.endswith("：") or fresh.startswith("付款日期为　　　　"):
        # 复核读回日期也不能抹去现行页已明确识出的作废或不同字段的标签。
        app.state.ocr_provider = ArrivalPage(
            "实际到货日期为2031年4月20日。", (0.10, 0.82, 0.51, 0.86)
        )
    logs = case.get("calibration-logs")
    assert_status(decide(case, [change]), 422)
    assert_status(decide(case, [{**change, "source": source}]), 422)
    assert "actual_arrival_date" not in formal(case)
    assert case.get("calibration-logs") == logs
    reference = case.get(f"formal-evidence/{old['id']}")
    assert isinstance(reference, dict)
    assert reference["value"] == old["value"]
    assert reference["evidence"] == old["evidence"]


@pytest.mark.parametrize("separate_boxes", [False, True])
def test_a_saved_date_can_be_reused_in_a_clause_separate_from_a_void_old_date(
    review_case: ReviewCase, separate_boxes: bool
) -> None:
    case = review_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    clause = "原约定交货日期已作废；乙方应于2031年4月20日交货。"
    full_box = [0.10, 0.80, 0.90, 0.84]

    class TwoVersions:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            lines = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no == 2 and separate_boxes:
                old, new = clause.split("；")
                return [
                    *(item for item in lines if item["text"] != DELIVERY_DATE),
                    {**line(old + "；", 48, 640), "bbox": [0.10, 0.80, 0.56, 0.84]},
                    {**line(new, 312, 640), "bbox": [0.57, 0.80, 0.90, 0.84]},
                ]
            return [
                {**line(clause, 48, 640), "bbox": full_box}
                if item["text"] == DELIVERY_DATE
                else item
                for item in lines
            ]

    # 保留已知字段，再让经办人从同一原页选定新日期所在的分句。
    recognize(case)
    item = review_items(case)["delivery_date"]
    assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
    app.state.ocr_provider = TwoVersions()
    recognize(case, force=True)
    item = review_items(case)["delivery_date"]
    source = {"page_no": 2, "bbox": [0.61, 0.80, 0.81, 0.84], "text": "2031年4月20日"}
    change = {"item_id": item["id"], "action": "CORRECT", "value": "2031-04-20"}
    assert_status(decide(case, [{**change, "source": source}]), 204)
    old = formal(case)["delivery_date"]

    clause = "原约定交货日期已作废；乙方应于　　交货。"
    recognize(case, force=True)
    assert_status(decide(case, [{"item_id": item["id"], "action": "KEEP_PENDING"}]), 204)
    assert_status(decide(case, [change]), 204)
    assert formal(case)["delivery_date"]["evidence"] == old["evidence"]


def test_date_correction_without_new_box_uses_existing_field_origin(
    review_case: ReviewCase,
) -> None:
    case = review_case
    first_reads_wrong_delivery_date(case)
    date = review_items(case)["delivery_date"]
    assert date["value"] == "2031-04-19"
    assert_status(decide(case, [{"item_id": date["id"], "action": "CONFIRM"}]), 204)
    approved = formal(case)["delivery_date"]
    assert approved["evidence"] == date["evidence"]
    logs = case.get("calibration-logs")
    assert_status(decide(case, [{"item_id": date["id"], "action": "CONFIRM"}]), 204)
    assert case.get("calibration-logs") == logs
    assert_status(
        decide(case, [{"item_id": date["id"], "action": "CORRECT", "value": "2031-04-18"}]),
        204,
    )
    corrected = formal(case)["delivery_date"]
    assert corrected["evidence"] == date["evidence"]
    assert corrected["value"] == "2031-04-18"
    assert any(
        DELIVERY_DATE == line["text"] and not line["manual"] for line in corrected["context"]
    )
    assert case.recognition.calls == [(2, "LOCAL_CPU")]
    assert_status(decide(case, [{"item_id": date["id"], "action": "KEEP_PENDING"}]), 204)
    assert "delivery_date" not in formal(case)


@pytest.mark.parametrize("leave_pending, shift", [(False, 0.0), (True, 0.0), (True, 0.045)])
def test_refuted_first_read_cannot_be_published_again(
    review_case: ReviewCase, leave_pending: bool, shift: float
) -> None:
    case = review_case
    first_reads_wrong_delivery_date(case)
    if shift:
        app = case.client.app
        assert isinstance(app, FastAPI)

        class ShiftedDateReread:
            def recognize_page(self, original: bytes, page_no: int, *, engine: str):
                originals = case.recognition.recognize_page(original, page_no, engine=engine)
                for row in originals:
                    if page_no == 2 and row["text"] == DELIVERY_DATE:
                        x1, y1, x2, y2 = row["bbox"]
                        row = {**row, "bbox": [x1 - shift, y1, x2 - shift, y2]}
                    yield row

        app.state.ocr_provider = ShiftedDateReread()
    fields = review_items(case)
    item_id = fields["delivery_date"]["id"]
    correction = {"item_id": item_id, "action": "CORRECT", "value": "2031-04-18"}
    assert_status(decide(case, [correction]), 204)
    assert formal(case)["delivery_date"]["value"] == "2031-04-18"
    if leave_pending:
        assert_status(decide(case, [{"item_id": item_id, "action": "KEEP_PENDING"}]), 204)
    before = formal(case)
    fields = review_items(case)
    logs = case.get("calibration-logs")
    case.recognition.calls.clear()
    bad = {**correction, "value": "2031-04-19"}
    same_box = {
        "page_no": 2,
        "bbox": [0.54, 0.49, 0.67, 0.522] if shift else [0.30, 0.485, 0.68, 0.527],
        "text": "2031年4月19日",
    }

    for change in (bad, {**bad, "source": same_box}):
        assert_status(
            decide(
                case,
                [
                    {
                        "item_id": fields["contract_total"]["id"],
                        "action": "CORRECT",
                        "value": "190000",
                    },
                    change,
                ],
            ),
            422,
        )
        assert formal(case) == before
        assert review_items(case) == fields
        assert case.get("calibration-logs") == logs
    assert case.recognition.calls == [(2, "LOCAL_CPU"), (2, "LOCAL_CPU")]


def test_date_correction_without_new_box_rejects_an_unrelated_legacy_anchor(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    fields = review_items(case)
    date = fields["delivery_date"]
    amount = fields["contract_total"]["evidence"][0]
    app = case.client.app
    assert isinstance(app, FastAPI)
    # 模拟旧版本保留的错误框。只从公开入口观察本次校准。
    with app.state.session_factory() as db:
        row = db.get_one(ReviewFact, date["id"])
        row.manual = True
        row.data = {
            **row.data,
            "value": None,
            "status": "PENDING",
            "evidence": [{**amount, "manual": True, "text": "2031年4月19日"}],
        }
        row.current_evidence_id = None
        db.commit()
    logs = case.get("calibration-logs")
    assert_status(
        decide(case, [{"item_id": date["id"], "action": "CORRECT", "value": "2031-04-19"}]),
        422,
    )
    assert "delivery_date" not in formal(case)
    assert case.get("calibration-logs") == logs
