"""覆盖识别失败恢复和并发更正时的事务边界。"""

from time import monotonic, sleep

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    ReviewCase,
    correction,
    decide,
    formal,
    line,
    published_library,  # noqa: F401 - 提供已发布资料库夹具
    recognize,
    review_case,  # noqa: F401 - 复用冻结流程建立普通用户、文件和识别结果
    review_items,
)
from test_review_date_source_binding import use_date_reread
from test_system_contract import assert_status

from app.modules.knowledge import recognition as scan_recognition
from app.modules.knowledge.recognition import (
    RecognitionError,
    electronic_continuation,
    electronic_tables,
    inspect_pages,
)
from app.modules.knowledge.review_extraction import extract, recalculated
from app.modules.knowledge.review_types import RecognitionPage, SourceLine
from app.modules.knowledge.table_review import document_tables


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_retry_preserves_manual_value_and_evidence_history(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    original = formal(case)
    assert_status(decide(case, correction(review_items(case))), 204)
    approved = formal(case)
    events = case.get("calibration-logs")

    class FailingProvider:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str) -> None:
            raise RecognitionError("离线模型丢失")

    application = case.client.app
    assert isinstance(application, FastAPI)
    application.state.ocr_provider = FailingProvider()
    assert_status(
        case.client.post(
            case.url("recognition"), headers=case.reviewer.auth, json={"force_ocr": True}
        ),
        202,
    )
    deadline = monotonic() + 8
    while monotonic() < deadline:
        job = case.get("recognition")
        assert isinstance(job, dict)
        if job["status"] == "FAILED":
            assert "离线模型" in job["error"]
            break
        sleep(0.05)
    else:
        raise AssertionError("缺少失败回执")

    assert formal(case) == approved
    assert_status(case.client.get(case.url("preview?page=3"), headers=case.reviewer.auth), 200)
    application.state.ocr_provider = case.recognition
    recognize(case, force=True)
    assert formal(case) == approved
    assert case.get("calibration-logs") == events
    old = case.get(f"formal-evidence/{original['contract_total']['id']}")
    assert isinstance(old, dict)
    assert old["replacement"]["id"] == approved["contract_total"]["id"]


def test_stale_batch_rejects_all_changes_and_keeps_unrelated_revisions(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    initial = review_items(case)
    before = formal(case)
    subtotal = initial["spare_subtotal"]
    assert_status(
        decide(case, [{"item_id": subtotal["id"], "action": "CORRECT", "value": "120000"}]),
        422,
    )
    assert "spare_subtotal" not in formal(case)
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": initial["contract_total"]["id"],
                    "action": "CORRECT",
                    "value": "180000",
                },
                {
                    "item_id": initial["advance_payment"]["id"],
                    "action": "CORRECT",
                    "value": "55000",
                },
            ],
        ),
        422,
    )
    assert formal(case) == before
    rate = initial["advance_rate"]
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": rate["id"],
                    "revision": rate["revision"],
                    "action": "CORRECT",
                    "value": "0.35",
                }
            ],
        ),
        204,
    )
    approved = formal(case)
    events = case.get("calibration-logs")
    assert approved["advance_payment"]["id"] != before["advance_payment"]["id"]
    assert approved["delivery_date"]["id"] == before["delivery_date"]["id"]
    stale = correction(initial)
    stale[1]["revision"] = rate["revision"]
    assert_status(decide(case, stale), 409)
    assert formal(case) == approved
    assert case.get("calibration-logs") == events


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_title_only_correction_requires_a_separate_source_anchor(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    case.recognition.has_deadline_line = False
    recognize(case, force=True)
    use_date_reread(case)
    row = review_items(case)["completion_deadline"]
    change = {"item_id": row["id"], "action": "CORRECT", "value": "2031-05-07"}
    assert_status(decide(case, [change]), 422)
    assert "completion_deadline" not in formal(case)
    source = {
        "page_no": 3,
        "text": "2031年5月7日前供货完毕。",
        "bbox": [0.079, 0.117, 0.51, 0.15],
    }
    assert_status(decide(case, [{**change, "source": {**source, "page_no": 4}}]), 422)
    assert_status(decide(case, [{**change, "source": source}]), 204)
    evidence = formal(case)["completion_deadline"]
    assert evidence["evidence"][0]["page_no"] == 3
    assert evidence["evidence"][0]["text"] == source["text"]
    assert evidence["context"][0]["page_no"] == 2


@pytest.mark.parametrize(
    "text",
    [
        "首批备件无须于2031年4月18日交货。",
        "双方未约定于2031年4月18日交货。",
        "双方约定不于2031年4月18日交货。",
        "双方约定于2031年4月18日前后交货。",
        "双方尚未就本项目备件约定于2031年4月18日交货。",
        "双方原则上约定于2031年4月18日交货。",
        "经甲方书面确认后乙方须于2031年4月18日交货。",
        "首批备件最早于2031年4月18日交货。",
        "本批电机经甲方确认后应于2031年4月18日交货。",
        "本批电机原则上应于2031年4月18日交货。",
        "本批电机和变压器应于2031年4月18日交货。",
        "本批电机并非必须于2031年4月18日交货。",
        "本批电机具备安装条件时应于2031年4月18日交货。",
        "本批电机不是必须于2031年4月18日交货。",
        "本批电机通过出厂检验后才须于2031年4月18日交货。",
        "本批电机质检合格后乙方应于2031年4月18日交货。",
        "本批电机调试合格后其配件应于2031年4月18日交货。",
        "本批电机质检结束后备件应于2031年4月18日交货。",
        "本批电机质检合格的情况下其配件应于2031年4月18日交货。",
        "本批电机质检合格时备件应于2031年4月18日交货。",
        "本批如需补发垫片应于2031年4月18日交货。",
        "本批只有发生故障时才须补发垫片并于2031年4月18日交货。",
    ],
)
def test_negative_or_bounded_clause_does_not_publish_a_due_date(text: str) -> None:
    source = SourceLine(
        page_no=1,
        text=text,
        bbox=(0.05, 0.1, 0.9, 0.15),
        confidence=1,
    )
    result = extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=[source])])
    assert [(item.field, item.status, item.value) for item in result] == [
        ("delivery_date", "PENDING", None),
    ]


@pytest.mark.parametrize(
    "lead",
    ["本批电机调试合格后", "本批如需补发垫片", "本批电机质检合格的情况下", "如需供应商补发垫片，"],
)
def test_split_delivery_condition_stays_pending_with_both_original_boxes(lead: str) -> None:
    condition = SourceLine(page_no=1, text=lead, bbox=(0.05, 0.10, 0.5, 0.13), confidence=1)
    due = SourceLine(
        page_no=1, text="乙方应于2031年4月18日交货。", bbox=(0.05, 0.14, 0.7, 0.17), confidence=1
    )
    [result] = extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=[condition, due])])
    assert (result.status, result.value, result.evidence, result.context) == (
        "PENDING",
        None,
        [due],
        [condition],
    )


@pytest.mark.parametrize("delivery", ["交货日期：2031年4月18日", "乙方应于2031年4月18日交货。"])
def test_preceding_independent_condition_does_not_qualify_delivery(delivery: str) -> None:
    prior = SourceLine(
        page_no=1, text="本批电机在高温情况下应停机。", bbox=(0.05, 0.10, 0.7, 0.13), confidence=1
    )
    due = SourceLine(page_no=1, text=delivery, bbox=(0.05, 0.14, 0.7, 0.17), confidence=1)
    [result] = extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=[prior, due])])
    assert (result.status, result.value, result.evidence) == ("READY", "2031-04-18", [due])


def test_conflicting_amount_requires_one_confirmed_box_for_formal_evidence(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    app = case.client.app
    assert isinstance(app, FastAPI)

    class DuplicateTotal:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            records = case.recognition.recognize_page(original, page_no, engine=engine)
            return [*records, line("合同总金额：18万元", 48, 702)] if page_no == 3 else records

    app.state.ocr_provider = DuplicateTotal()
    recognize(case, force=True)
    field = review_items(case)["contract_total"]
    assert field["requires_source"] is True
    assert "contract_total" not in formal(case)
    decision = {"item_id": field["id"], "action": "CORRECT", "value": "180000"}
    assert_status(decide(case, [decision]), 422)
    assert_status(decide(case, [{"item_id": field["id"], "action": "KEEP_PENDING"}]), 204)
    field = review_items(case)["contract_total"]
    assert field["requires_source"] is True
    assert_status(decide(case, [decision]), 422)
    wrong_source = next(anchor for anchor in field["evidence"] if "78万元" in anchor["text"])
    assert_status(decide(case, [{**decision, "source": wrong_source}]), 422)
    assert_status(decide(case, [{**decision, "source": {**wrong_source, "text": "78万元"}}]), 422)
    source = next(anchor for anchor in field["evidence"] if "18万元" in anchor["text"])
    assert_status(decide(case, [{**decision, "source": {**source, "text": "18万元"}}]), 204)
    confirmed = formal(case)["contract_total"]
    assert confirmed["value"] == "180000"
    assert [anchor["page_no"] for anchor in confirmed["evidence"]] == [source["page_no"]]
    assert any("78万元" in anchor["text"] for anchor in confirmed["context"])


def test_selected_scalar_evidence_must_be_legible_and_match_correction(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    items = review_items(case)
    delivery = items["delivery_date"]
    date_anchor = {**delivery["evidence"][0], "text": "2031年4月18日。"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": delivery["id"],
                    "action": "CORRECT",
                    "value": "2031-04-19",
                    "source": date_anchor,
                }
            ],
        ),
        422,
    )
    price = items["spare_unit_price"]
    illegible_anchor = {**price["evidence"][0], "text": "备件单价：██万元"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": price["id"],
                    "action": "CORRECT",
                    "value": "60000",
                    "source": illegible_anchor,
                }
            ],
        ),
        422,
    )
    assert "spare_unit_price" not in formal(case)
    assert "spare_subtotal" not in formal(case)


@pytest.mark.parametrize(
    "goods",
    [
        "本批电机",
        "首批数控折弯机",
        "本批 X3 型变压器",
        "本批和面机",
        "本批高低温环境条件试验箱",
        "本批螺栓",
        "本批轴承",
        "本批垫片",
        "本批螺丝",
        "本批垫圈",
    ],
)
def test_direct_contract_obligation_publishes_the_date_for_named_goods(goods: str) -> None:
    source = SourceLine(
        page_no=1,
        text=f"{goods}应于2031年4月18日交货。",
        bbox=(0.05, 0.1, 0.9, 0.15),
        confidence=1,
    )
    [due] = extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=[source])])
    assert (due.field, due.status, due.value, due.evidence) == (
        "delivery_date",
        "READY",
        "2031-04-18",
        [source],
    )


def test_conflicting_subtotal_preserves_dependencies_and_can_be_human_calibrated() -> None:
    texts = [
        "备件数量：2台",
        "备件单价：6万元",
        "备件小计：18万元",
        "备件小计 = 备件数量 × 备件单价",
    ]
    page = RecognitionPage(
        page_no=1,
        source="ELECTRONIC",
        lines=[
            SourceLine(page_no=1, text=text, bbox=(0.1, i / 10, 0.9, i / 10 + 0.04), confidence=1)
            for i, text in enumerate(texts)
        ],
    )
    facts = {item.field: item for item in extract([page])}
    subtotal = facts["spare_subtotal"]
    assert subtotal.dependencies == ["spare_quantity", "spare_unit_price"]
    assert (
        recalculated(subtotal, [facts["spare_quantity"], None], reviewed_amount=True).value is None
    )
    inputs = [facts[key] for key in subtotal.dependencies]
    assert recalculated(subtotal, inputs).status == "PENDING"
    reviewed = recalculated(subtotal, inputs, reviewed_amount=True)
    assert reviewed.value == "120000.00"
    assert texts[2] in [line.text for line in reviewed.evidence]


def test_headerless_electronic_continuation_preserves_cells_and_applies_reviewed_goods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def source(page: int, text: str, x: float, y: float) -> SourceLine:
        return SourceLine(page_no=page, text=text, bbox=(x, y, x + 0.12, y + 0.025), confidence=1)

    first = [
        source(1, "序号", 0.05, 0.12),
        source(1, "货物名称", 0.25, 0.12),
        source(1, "产品参数", 0.55, 0.12),
        source(1, "备注", 0.80, 0.12),
        source(1, "1", 0.05, 0.19),
        source(1, "电机检修台", 0.25, 0.19),
        source(1, "11. 调试时应保持设备通电。", 0.55, 0.19),
        source(1, "待现场核验", 0.80, 0.19),
    ]
    following = [
        source(2, "12. 连续通电后检查输出。", 0.55, 0.17),
        source(2, "现场检测", 0.80, 0.17),
        source(2, "2", 0.05, 0.24),
        source(2, "专用备件", 0.25, 0.24),
        source(2, "13. 防潮保存。", 0.55, 0.24),
        source(2, "现场复检", 0.80, 0.243),
    ]
    table = electronic_tables(first)
    assert electronic_continuation([source(2, "96. 合同变更事项。", 0.55, 0.17)], table[0]) is None
    continued = electronic_continuation(following, table[0])
    assert continued is not None
    for heading in (
        "第八条 违约责任",
        "第八章 验收条件",
        "第八节 验收要求",
        "附件一：验收清单",
        "附件A验收清单",
        "附件Ａ验收清单",
        "附件（Ａ）验收清单",
        "附件（２）验收清单",
        "附件Ⅱ验收清单",
        "附件ⅱ验收清单",
        "附件（ⅱ）验收清单",
    ):
        new_section = [source(2, heading, 0.05, 0.11), *following]
        assert electronic_continuation(new_section, table[0]) is None
        assert not extract(
            [
                RecognitionPage(page_no=1, source="ELECTRONIC", lines=first, tables=table),
                RecognitionPage(page_no=2, source="ELECTRONIC", lines=new_section),
            ]
        )
    pages = [
        RecognitionPage(page_no=1, source="ELECTRONIC", lines=first, tables=table),
        RecognitionPage(page_no=2, source="ELECTRONIC", lines=following, tables=[continued]),
    ]
    [item] = extract(pages)
    pending = document_tables(pages, [item])[0]
    assert pending["pages"] == [1, 2]
    assert pending["rows"][2][1] == ""
    approved = item.model_copy(
        update={
            "continuation_confirmed": True,
            "goods_owner": "1 电机检修台",
            "status": "CONFIRMED",
        }
    )
    current = document_tables(pages, [approved])[0]
    assert current["rows"][2][1] == "1 电机检修台"
    assert current["rows"][2][3] == "现场检测"
    assert current["rows"][3][3] == "现场复检"
    assert current["continuations"][0]["owner_cell"]["source"] == "HUMAN"
    assert continued.rows[0][1] == ""
    assert any(
        cell["text"] == following[0].text and cell["page_no"] == 2 for cell in current["cells"]
    )
    with_other_clause = pages[0].model_copy(
        update={"lines": [*first, source(1, "第八条 交货条款", 0.05, 0.72)]}
    )
    assert document_tables([with_other_clause, pages[1]], [approved])[0]["pages"] == [1, 2]
    for title in ("附件二：验收清单", "附件：验收清单"):
        with_new_annex = pages[0].model_copy(
            update={"lines": [*first, source(1, title, 0.05, 0.72)]}
        )
        assert not extract([with_new_annex, pages[1]])
        assert electronic_continuation(following, table[0], with_new_annex.lines) is None
        assert document_tables([with_new_annex, pages[1]], [approved])[0]["pages"] == [1]
    # 新附件即使复用原表头，也不能拼入上一张表。
    repeated_table_lines = [
        item.model_copy(update={"page_no": 2, "bbox": (x1, y1 + 0.04, x2, y2 + 0.04)})
        for item in first
        for x1, y1, x2, y2 in [item.bbox]
    ]
    appended = RecognitionPage(
        page_no=2,
        source="ELECTRONIC",
        lines=[source(2, "附件Ａ验收清单", 0.05, 0.11), *repeated_table_lines],
        tables=electronic_tables(repeated_table_lines),
    )
    assert [table["pages"] for table in document_tables([pages[0], appended], [])] == [[1], [2]]
    annex_start = pages[0].model_copy(
        update={"lines": [source(1, "附表一 验收记录", 0.05, 0.05), *first]}
    )
    for heading, same_annex in (
        ("附表一（续）", True),
        ("附表一：验收记录（续）", True),
        ("附表一：采购清单（续）", False),
        ("附表二（续）", False),
    ):
        annex_lines = [source(2, heading, 0.05, 0.05), *following]
        detail = pages[1].model_copy(update={"lines": annex_lines})
        assert bool(extract([annex_start, detail])) is same_annex
        assert bool(electronic_continuation(annex_lines, table[0], annex_start.lines)) is same_annex
        assert document_tables([annex_start, detail], extract([annex_start, detail]))[0][
            "pages"
        ] == ([1, 2] if same_annex else [1])
    third_lines = [
        source(3, "附表一：验收记录（续）", 0.05, 0.05),
        source(3, "14. 再次检查输出。", 0.55, 0.16),
    ]
    third_table = electronic_continuation(third_lines, continued, following, "附表一 验收记录")
    assert third_table is not None
    third = RecognitionPage(page_no=3, source="ELECTRONIC", lines=third_lines, tables=[third_table])
    chain = [annex_start, pages[1], third]
    links = extract(chain)
    assert [item.evidence[0].page_no for item in links] == [2, 3]
    assert document_tables(chain, links)[0]["pages"] == [1, 2, 3]
    middle = [
        source(2, "序号", 0.05, 0.09),
        source(2, "货物名称", 0.25, 0.09),
        source(2, "产品参数", 0.55, 0.09),
        source(2, "备注", 0.80, 0.09),
        source(2, "2", 0.05, 0.20),
        source(2, "液压备件", 0.25, 0.20),
        source(2, "12. 连续通电后检查输出。", 0.55, 0.20),
    ]
    final_lines = [third_lines[0], source(3, "13. 再次检查输出。", 0.55, 0.16)]
    monkeypatch.setattr(
        scan_recognition,
        "inspect_pages",
        lambda *_args, **_kwargs: {1: annex_start.lines, 2: middle, 3: final_lines},
    )
    monkeypatch.setattr(scan_recognition, "raster", lambda _data, _page: None)
    monkeypatch.setattr(scan_recognition, "with_stamp_flags", lambda lines, _image: lines)

    class NoScanProvider:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            pytest.fail("纯电子页不得调用扫描识别")

    repeated = scan_recognition.recognize(b"", force=False, provider=NoScanProvider())
    assert [len(page.tables) for page in repeated] == [1, 1, 1]
    assert document_tables(repeated, extract(repeated))[0]["pages"] == [1, 2, 3]


@pytest.mark.parametrize(("header_lines", "pieces"), [(1, 1), (10, 1), (10, 4)])
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_electronic_header_above_smaller_scan_still_runs_page_ocr(
    header_lines: int, pieces: int
) -> None:
    # 图块约占原页 15%，放在电子页眉下方。
    layer = " ".join(
        f"BT /F1 13 Tf 35 {755 - i * 32} Td (Electronic header row {i}) Tj ET"
        for i in range(header_lines)
    )
    blocks = " ".join(
        f"q {400 // pieces} 0 0 180 {35 + i * (400 // pieces)} 120 cm /Scan Do Q"
        for i in range(pieces)
    )
    drawing = (layer + " " + blocks).encode()
    nodes = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> /XObject << /Scan 5 0 R >> >> /Contents 6 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x88\nendstream"
        ),
        f"<< /Length {len(drawing)} >>\nstream\n".encode() + drawing + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, node in enumerate(nodes, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + node + b"\nendobj\n")
    start = len(data)
    data.extend(b"xref\n0 7\n0000000000 65535 f \n")
    data.extend("".join(f"{offset:010} 00000 n \n" for offset in offsets).encode())
    data.extend(f"trailer\n<< /Root 1 0 R /Size 7 >>\nstartxref\n{start}\n%%EOF\n".encode())
    assert inspect_pages(bytes(data), force=False) == {1: []}


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_reviewed_subtotal_retains_approval_when_only_an_input_source_changes(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    app = case.client.app
    assert isinstance(app, FastAPI)

    class ContradictingPrint:
        quantity_y = 584

        def recognize_page(self, original: bytes, page_no: int, *, engine: str):
            values = case.recognition.recognize_page(original, page_no, engine=engine)
            if page_no == 2:
                return [
                    line("备件数量：2台", 48, self.quantity_y)
                    if value["text"] == "备件数量：2台"
                    else value
                    for value in values
                ]
            return [*values, line("备件小计：18万元", 48, 688)] if page_no == 3 else values

    provider = ContradictingPrint()
    app.state.ocr_provider = provider
    recognize(case, force=True)
    items = review_items(case)
    unit_price = items["spare_unit_price"]["id"]
    assert_status(
        decide(
            case,
            [
                {"item_id": unit_price, "action": "CORRECT", "value": "60000"},
                {"item_id": items["spare_subtotal"]["id"], "action": "CORRECT", "value": "120000"},
            ],
        ),
        204,
    )
    before = formal(case)["spare_subtotal"]
    evidence = {"page_no": 3, "text": "备件单价：6万元", "bbox": [0.09, 0.46, 0.32, 0.5]}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": unit_price,
                    "action": "CORRECT",
                    "value": "60000",
                    "source": evidence,
                }
            ],
        ),
        204,
    )
    after = formal(case)["spare_subtotal"]
    assert after["value"] == before["value"] == "120000.00"
    assert any(
        item["text"] == evidence["text"] and item["bbox"] == evidence["bbox"]
        for item in after["evidence"]
    )
    assert review_items(case)["spare_subtotal"]["status"] == "CONFIRMED"
    provider.quantity_y = 603
    recognize(case, force=True)
    revised = formal(case)["spare_subtotal"]
    assert revised["value"] == "120000.00"
    assert any(
        source["bbox"] == line("备件数量：2台", 48, 603)["bbox"] for source in revised["evidence"]
    )
    manual_source = {"page_no": 2, "text": "核准小计 12万元", "bbox": [0.12, 0.61, 0.5, 0.64]}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": items["spare_subtotal"]["id"],
                    "action": "CORRECT",
                    "value": "120000",
                    "source": manual_source,
                }
            ],
        ),
        204,
    )
    assert any(
        source["text"] == manual_source["text"] and source["page_no"] == 2
        for source in formal(case)["spare_subtotal"]["evidence"]
    )


@pytest.mark.parametrize(
    ("printed", "expected"),
    [("12万元", "120000"), ("12万元（含税）", "120000"), ("按另行协定的金额", None)],
)
def test_advance_formula_with_printed_result_needs_the_underlying_amount(
    printed: str, expected: str | None
) -> None:
    texts = [
        "合同总金额：18万元",
        "预付款比例：20%",
        f"预付款：合同总金额 × 预付款比例 = {printed}",
    ]
    sources = [
        SourceLine(page_no=1, text=text, bbox=(0.1, i / 10, 0.9, i / 10 + 0.04), confidence=1)
        for i, text in enumerate(texts)
    ]
    facts = {
        item.field: item
        for item in extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=sources)])
    }
    derived = facts["advance_payment"]
    assert derived.dependencies == ["contract_total", "advance_rate"]
    assert derived.printed_value == expected
    assert recalculated(derived, [None, facts["advance_rate"]], reviewed_amount=True).value is None
    assert (
        recalculated(derived, [facts["contract_total"], facts["advance_rate"]]).status == "PENDING"
    )
