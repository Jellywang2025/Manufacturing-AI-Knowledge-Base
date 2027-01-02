"""AC-02 引文逐字核对器的独立正反对照，不进入产品或业务夹具。"""

from copy import deepcopy

import pytest

from tests.spec07_excerpt_lines import Box, RawLine, matching_excerpt_lines

DOCUMENT = {"id": 4, "version": "v1"}


def recognition(*lines: RawLine, page_no: int = 1) -> dict[str, object]:
    return {"pages": [{"page_no": page_no, "lines": [
        {"page_no": page_no, "text": line.text, "bbox": list(line.bbox)} for line in lines
    ]}]}


def citation(excerpt: str, bbox: Box = (0, 0, 1, 1), **fields: object) -> dict[str, object]:
    return {
        "document_id": DOCUMENT["id"], "document_version": DOCUMENT["version"],
        "page_no": 1, "bbox": list(bbox), "excerpt": excerpt, **fields,
    }


# e1354 华兴首败记录的原文与原框，页首两行保留原行次序。
HUAXING = (
    RawLine(1, "# HT-2026-018 违约金条款",
            (0.04090909090909091, 0.030821917808219176, 0.9590909090909091, 0.05)),
    RawLine(2, "合同编号：HT-2026-018",
            (0.04090909090909091, 0.0773972602739726, 0.9590909090909091, 0.09657534246575343)),
    RawLine(3, "第八条约定，因供方原因逾期交货，每逾期一日按未交付部分货款的万分之五计付违约",
            (0.04090909090909091, 0.10068493150684932, 0.9590909090909091, 0.11986301369863013)),
    RawLine(4, "金。",
            (0.04090909090909091, 0.12397260273972603, 0.9590909090909091, 0.14315068493150684)),
    RawLine(5, "累计违约金不超过未交付部分货款的百分之五。双方书面确认的延期按新交期计算。",
            (0.04090909090909091, 0.14726027397260275, 0.9590909090909091, 0.16643835616438357)),
)
HUAXING_BOX = (0.04090909090909091, 0.10068493150684932, 0.9590909090909091, 0.14315068493150684)


@pytest.mark.parametrize("line_break", ["", "\n"], ids=["物理折行", "原样换行"])
def test_huaxing_red_lines_are_preserved(line_break: str) -> None:
    item = citation(
        f"第八条约定，因供方原因逾期交货，每逾期一日按未交付部分货款的万分之五计付违约{line_break}金。",
        HUAXING_BOX,
    )
    original = recognition(*HUAXING)
    unchanged = deepcopy(original)

    assert matching_excerpt_lines(item, DOCUMENT, original) == HUAXING[2:4]
    assert original == unchanged


# e1354 已验收电子 PDF 的公开识别行，测试只复制文本和几何快照。
PDF_FIRST = RawLine(2, "未按节点交付的，逾期违",
                    (0.07620312571525574, 0.19793998718261718, 0.3146843671798706, 0.2142675018310547))
PDF_SECOND = "约金按逾期日数计付，日标准万分之七。"
PDF_CLAUSE = "未按节点交付的，逾期违约金按逾期日数计付，日标准万分之七。"


def test_pdf_lines_join_only_with_same_column_geometry() -> None:
    second = RawLine(3, PDF_SECOND,
                     (0.07637812495231629, 0.22162002563476563, 0.45464062690734863, 0.2380175018310547))
    bounds = (0.07620312571525574, 0.19793998718261718, 0.45464062690734863, 0.2380175018310547)

    source = {"id": 5, "version": "签署版"}
    heading = RawLine(1, "合同编号：PACT-874",
                      (0.07594062685966492, 0.06043998718261719, 0.34767186641693115, 0.07676750183105469))
    item = citation(PDF_CLAUSE, bounds, document_id=5, document_version="签署版", page_no=2)
    assert matching_excerpt_lines(
        item, source, recognition(heading, PDF_FIRST, second, page_no=2),
    ) == (PDF_FIRST, second)


@pytest.mark.parametrize("excerpt", [PDF_CLAUSE, "未按节点交付的，逾期违\n约金按逾期日数计付，日标准万分之七。"])
def test_cross_column_pdf_fails_even_with_literal_newline(excerpt: str) -> None:
    second = RawLine(3, PDF_SECOND,
                     (0.5482531070709229, 0.22162002563476563, 0.9265155792236328, 0.2380175018310547))
    bounds = (0.07620312571525574, 0.19793998718261718, 0.9265155792236328, 0.2380175018310547)

    source = {"id": 6, "version": "签署版"}
    heading = RawLine(1, "合同编号：PACT-875",
                      (0.07594062685966492, 0.06043998718261719, 0.3470812559127808, 0.07676750183105469))
    item = citation(excerpt, bounds, document_id=6, document_version="签署版", page_no=2)
    assert not matching_excerpt_lines(
        item, source, recognition(heading, PDF_FIRST, second, page_no=2),
    )


FIRST = RawLine(1, "未交付 12 件，", (0.08, 0.10, 0.42, 0.12))
SECOND = RawLine(2, "不减免　违约金。", (0.08, 0.135, 0.42, 0.155))
THIRD = RawLine(3, "按日，按日。", (0.08, 0.16, 0.24, 0.18))
TWO_LINES = (0.08, 0.10, 0.42, 0.155)


@pytest.mark.parametrize(("excerpt", "expected"), [
    ("未交付 12 件，不减免　违约金。按日，按日。", (FIRST, SECOND, THIRD)),
    ("未交付 12 件，不减免　违约金。\n按日，按日。", (FIRST, SECOND, THIRD)),
])
def test_quote_preserves_existing_characters_and_legitimate_substrings(
    excerpt: str, expected: tuple[RawLine, ...],
) -> None:
    assert matching_excerpt_lines(
        citation(excerpt), DOCUMENT, recognition(FIRST, SECOND, THIRD),
    ) == expected


@pytest.mark.parametrize("excerpt", [
    "未交付12 件，不减免　违约金。", "未交付 12 件，不减免违约金。",
    "未交付 12 件，减免　违约金。", "未交付 12 件，不减免　违约。",
    "未交付 13 件，不减免　违约金。", "未交付 12 套，不减免　违约金。",
    "未交付 12 件,不减免　违约金。", "未交付 12 件， 不减免　违约金。",
    "不减免　违约金。未交付 12 件，",
    "交付 12 件", "交付 12 件，", "交付 12 件，不减免　违约金。",
    "交付 12 件，\n不减免　违约金。", "12 件，\n不减免　违约金。按日，",
    "未交付 12 件，不减免　违约金。按日，",
    "未交付 12 件，不减免　违约金。按日。",
    "未交付 12 件，不减免　违约金。按日，按日，按日。",
])
def test_changed_text_is_rejected(excerpt: str) -> None:
    assert not matching_excerpt_lines(
        citation(excerpt), DOCUMENT, recognition(FIRST, SECOND, THIRD),
    )


def test_distinct_other_column_row_does_not_interrupt_this_column() -> None:
    other_column = RawLine(2, "其他栏文字", (0.56, 0.122, 0.78, 0.131))
    below = RawLine(3, SECOND.text, SECOND.bbox)

    assert matching_excerpt_lines(
        citation("未交付 12 件，不减免　违约金。", TWO_LINES), DOCUMENT,
        recognition(FIRST, other_column, below),
    ) == (FIRST, below)


@pytest.mark.parametrize("middle", [
    RawLine(2, "同栏框外", (0.06, 0.122, 0.41, 0.131)),
    RawLine(2, "同栏部分框外", (0.08, 0.122, 0.45, 0.131)),
    RawLine(2, "左端不齐仍占同栏", (0.32, 0.122, 0.40, 0.131)),
    RawLine(2, "", (0.08, 0.122, 0.42, 0.131)),
    RawLine(2, "坐标不明", (0, 0, 0, 0)),
], ids=["左侧框外", "右侧框外", "不能当成续行", "空行", "坏坐标"])
@pytest.mark.parametrize("line_break", ["", "\n"], ids=["物理折行", "原样换行"])
def test_intervening_same_column_lines_cannot_be_discarded(
    middle: RawLine, line_break: str,
) -> None:
    assert not matching_excerpt_lines(
        citation(f"未交付 12 件，{line_break}不减免　违约金。", TWO_LINES), DOCUMENT,
        recognition(FIRST, middle, SECOND),
    )


def test_intervening_physical_row_cannot_be_hidden_by_reported_order() -> None:
    middle = RawLine(3, "物理位置仍在两行之间", (0.08, 0.122, 0.42, 0.131))

    assert not matching_excerpt_lines(
        citation("未交付 12 件，\n不减免　违约金。", TWO_LINES),
        DOCUMENT, recognition(FIRST, SECOND, middle),
    )


@pytest.mark.parametrize(("first", "second", "excerpt"), [
    (SECOND, FIRST, "不减免　违约金。\n未交付 12 件，"),
    (FIRST, RawLine(2, SECOND.text, (0.08, 0.21, 0.42, 0.23)), "未交付 12 件，不减免　违约金。"),
    (FIRST, RawLine(2, SECOND.text, (0.14, 0.10, 0.48, 0.12)), "未交付 12 件，\n不减免　违约金。"),
    (FIRST, RawLine(2, SECOND.text, (0.14, 0.135, 0.48, 0.155)), "未交付 12 件，不减免　违约金。"),
], ids=["源顺序倒序", "间距过远", "同一水平行", "左缘偏移无法证实同栏"])
def test_raw_order_and_geometry_must_both_support_wrap(
    first: RawLine, second: RawLine, excerpt: str,
) -> None:
    assert not matching_excerpt_lines(citation(excerpt), DOCUMENT, recognition(first, second))


@pytest.mark.parametrize("fields", [
    {"document_id": 5}, {"document_version": "v2"}, {"page_no": 2},
    {"bbox": [0.08, 0.10, 0.42, 0.14]}, {"bbox": [0.09, 0.10, 0.42, 0.18]},
    {"bbox": [0, 0, 0, 0]}, {"bbox": [0, 0, 1, 1.01]},
    {"bbox": [0, 0, 1, float("nan")]}, {"excerpt": ""},
])
def test_quote_rejects_wrong_source_metadata_or_region(fields: dict[str, object]) -> None:
    item = citation("未交付 12 件，不减免　违约金。")
    item.update(fields)

    assert not matching_excerpt_lines(item, DOCUMENT, recognition(FIRST, SECOND))


@pytest.mark.parametrize("field", ["document_id", "document_version", "page_no", "bbox", "excerpt"])
def test_quote_without_required_field_has_no_proof(field: str) -> None:
    item = citation("未交付 12 件，不减免　违约金。")
    del item[field]

    assert not matching_excerpt_lines(item, DOCUMENT, recognition(FIRST, SECOND))


def test_source_detail_without_version_has_no_proof() -> None:
    assert not matching_excerpt_lines(
        citation("未交付 12 件，"), {"id": 4}, recognition(FIRST),
    )


@pytest.mark.parametrize("line_break", ["", "\n"], ids=["物理折行", "原样换行"])
def test_two_pages_cannot_complete_a_quote(line_break: str) -> None:
    original = {"pages": [
        {"page_no": 1, "lines": [{"text": FIRST.text, "bbox": list(FIRST.bbox)}]},
        {"page_no": 2, "lines": [{"text": SECOND.text, "bbox": list(SECOND.bbox)}]},
    ]}
    assert not matching_excerpt_lines(
        citation(f"未交付 12 件，{line_break}不减免　违约金。"), DOCUMENT, original,
    )


def test_duplicate_reported_page_numbers_are_ambiguous() -> None:
    page = {"page_no": 1, "lines": [{"text": FIRST.text, "bbox": list(FIRST.bbox)}]}

    assert not matching_excerpt_lines(citation(FIRST.text), DOCUMENT, {"pages": [page, page]})


def test_single_line_substring_with_complete_sentence_boundaries_is_preserved() -> None:
    line = RawLine(1, "本次单独登记。核验 12 件。次日复核。", FIRST.bbox)

    assert matching_excerpt_lines(
        citation("核验 12 件。"), DOCUMENT, recognition(line),
    ) == (line,)


def test_wrapped_substring_can_start_and_end_at_complete_sentence_boundaries() -> None:
    first = RawLine(1, "本次单独登记。未交付 12 件，", FIRST.bbox)
    second = RawLine(2, "不减免　违约金。次日复核。", SECOND.bbox)

    assert matching_excerpt_lines(
        citation("未交付 12 件，不减免　违约金。"), DOCUMENT, recognition(first, second),
    ) == (first, second)


def test_line_break_before_negated_phrase_is_not_a_sentence_boundary() -> None:
    first = RawLine(1, "未", FIRST.bbox)
    second = RawLine(2, "交付 12 件。", SECOND.bbox)

    assert matching_excerpt_lines(
        citation("未交付 12 件。", TWO_LINES), DOCUMENT, recognition(first, second),
    ) == (first, second)
    assert not matching_excerpt_lines(
        citation("交付 12 件。", SECOND.bbox), DOCUMENT, recognition(first, second),
    )


@pytest.mark.parametrize("excerpt", ["核验 12", "核验 12.5", "核验 12 件。", "核验 2.5 件。"])
def test_quote_cannot_end_before_the_full_number_and_unit(excerpt: str) -> None:
    line = RawLine(1, "核验 12.5 件。", FIRST.bbox)

    assert not matching_excerpt_lines(citation(excerpt), DOCUMENT, recognition(line))


def test_citation_cannot_end_at_a_physical_break_before_the_unit() -> None:
    first = RawLine(1, "核验 12.5", FIRST.bbox)
    second = RawLine(2, " 件。", SECOND.bbox)

    assert matching_excerpt_lines(
        citation("核验 12.5 件。", TWO_LINES), DOCUMENT, recognition(first, second),
    ) == (first, second)
    assert not matching_excerpt_lines(
        citation("核验 12.5", FIRST.bbox), DOCUMENT, recognition(first, second),
    )


def test_repeated_sentence_inside_the_same_box_needs_a_unique_match() -> None:
    line = RawLine(1, "按日。按日。", FIRST.bbox)

    assert matching_excerpt_lines(citation(line.text), DOCUMENT, recognition(line)) == (line,)
    assert not matching_excerpt_lines(citation("按日。"), DOCUMENT, recognition(line))


def test_line_cannot_claim_another_page_inside_the_recognition_result() -> None:
    original = {"pages": [{"page_no": 1, "lines": [
        {"page_no": 2, "text": FIRST.text, "bbox": list(FIRST.bbox)},
    ]}]}

    assert not matching_excerpt_lines(citation(FIRST.text), DOCUMENT, original)


def test_article_label_alone_does_not_excuse_a_clipped_opening_row() -> None:
    first = RawLine(1, "不适用", FIRST.bbox)
    second = RawLine(2, "第八条约定。", SECOND.bbox)

    assert not matching_excerpt_lines(
        citation("第八条约定。", SECOND.bbox), DOCUMENT, recognition(first, second),
    )
