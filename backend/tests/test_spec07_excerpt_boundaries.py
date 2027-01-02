"""AC-02 引文核对的否定词与完整分句边界。"""

import pytest

from app.modules.exploration.documents import document_evidence, needs_manual_preview
from app.modules.knowledge.qa_material import Source
from app.modules.knowledge.review_source import SourceLine
from app.modules.knowledge.review_types import RecognitionPage
from tests.spec07_excerpt_lines import Box, RawLine, matching_excerpt_lines

DOCUMENT = {"id": 701, "version": "v1"}
FIRST_BOX = (0.08, 0.10, 0.105, 0.12)
OVERLAPPING_BOX = (0.08, 0.118, 0.42, 0.138)
OVERLAPPING_PAIR_BOX = (0.08, 0.10, 0.42, 0.138)
SENTENCE_BOX = (0.08, 0.10, 0.68, 0.12)
SEMICOLON_LINE = RawLine(1, "未交付 12.5 千克；次日　复核。", SENTENCE_BOX)


def excerpt_proof(excerpt: str, box: Box, *lines: RawLine) -> tuple[RawLine, ...]:
    citation = {
        "document_id": DOCUMENT["id"],
        "document_version": DOCUMENT["version"],
        "page_no": 1,
        "bbox": box,
        "excerpt": excerpt,
    }
    recognition = {"pages": [{"page_no": 1, "lines": [
        {"page_no": 1, "text": line.text, "bbox": line.bbox} for line in lines
    ]}]}
    return matching_excerpt_lines(citation, DOCUMENT, recognition)


@pytest.mark.parametrize(
    ("excerpt", "box"),
    [
        pytest.param("交付 12 件。", OVERLAPPING_BOX, id="B04-01"),
        pytest.param("交付 12 件。", OVERLAPPING_PAIR_BOX, id="B04-02"),
        pytest.param("交付12件。", OVERLAPPING_BOX, id="B04-03"),
        pytest.param("交付12件。", OVERLAPPING_PAIR_BOX, id="B04-04"),
    ],
)
def test_overlapping_line_boxes_do_not_hide_the_negation(excerpt: str, box: Box) -> None:
    first = RawLine(1, "未", FIRST_BOX)
    second = RawLine(2, excerpt, OVERLAPPING_BOX)

    assert excerpt_proof(excerpt, box, first, second) == ()


def test_adjacent_lines_accept_the_complete_negated_sentence() -> None:
    # B04-05：普通相邻折行的完整否定引文。
    first = RawLine(1, "未", FIRST_BOX)
    second = RawLine(2, "交付 12 件。", (0.08, 0.125, 0.42, 0.145))

    assert excerpt_proof("未交付 12 件。", (0.08, 0.10, 0.42, 0.145), first, second) == (
        first, second,
    )


def test_overlapping_boxes_allow_the_next_sentence_after_a_period() -> None:
    # B04-06：原文已有明确句界，微重叠不影响独立句的定位。
    first = RawLine(1, "另行登记。", (0.08, 0.10, 0.28, 0.12))
    second = RawLine(2, "交付 12 件。", OVERLAPPING_BOX)

    assert excerpt_proof("交付 12 件。", OVERLAPPING_BOX, first, second) == (second,)


@pytest.mark.parametrize(
    "excerpt",
    [
        pytest.param("未交付 12.5 千克；", id="B05-01"),
        pytest.param("次日　复核。", id="B05-02"),
        pytest.param("未交付 12.5 千克；次日　复核。", id="B05-03"),
    ],
)
def test_semicolon_clauses_can_be_quoted_verbatim(excerpt: str) -> None:
    assert excerpt_proof(excerpt, SENTENCE_BOX, SEMICOLON_LINE) == (SEMICOLON_LINE,)


def test_complete_sentence_inside_a_line_remains_quotable() -> None:
    # B05-04：同一行中完整的独立句仍可定位。
    line = RawLine(1, "首批已复核。核验 12 件。末批待复核。", SENTENCE_BOX)

    assert excerpt_proof("核验 12 件。", SENTENCE_BOX, line) == (line,)


@pytest.mark.parametrize(
    "excerpt",
    [
        pytest.param("未交付 12.", id="B05-05"),
        pytest.param("未交付 12.5", id="B05-06"),
        pytest.param("未交付 12.5 千", id="B05-07"),
        pytest.param("交付 12.5 千克；", id="B05-08"),
        pytest.param("未交付12.5 千克；", id="B05-09"),
        pytest.param("次日复核。", id="B05-10"),
    ],
)
def test_semicolon_clauses_do_not_allow_clipped_or_edited_text(excerpt: str) -> None:
    assert excerpt_proof(excerpt, SENTENCE_BOX, SEMICOLON_LINE) == ()


EQUAL_TOP_BOX = (0.08, 0.10, 0.42, 0.12)
ADJACENT_BOX = (0.08, 0.125, 0.42, 0.145)


@pytest.mark.slow
def test_equal_top_boxes_do_not_prove_a_sentence_start() -> None:
    first = RawLine(1, "未", FIRST_BOX)
    second = RawLine(2, "交付 12 件。", EQUAL_TOP_BOX)

    assert excerpt_proof(second.text, second.bbox, first, second) == ()


@pytest.mark.slow
@pytest.mark.parametrize("stop", ["；", ";"])
@pytest.mark.parametrize("separator", [" ", "　", " 　"], ids=["半角", "全角", "混合"])
def test_inter_clause_spacing_preserves_verbatim_matching(stop: str, separator: str) -> None:
    line = RawLine(1, f"已复核{stop}{separator}待次日　发运。", SENTENCE_BOX)

    assert excerpt_proof("待次日　发运。", line.bbox, line) == (line,)
    assert excerpt_proof(line.text, line.bbox, line) == (line,)
    assert excerpt_proof("待次日发运。", line.bbox, line) == ()
    assert excerpt_proof(f"已复核{stop}待次日　发运。", line.bbox, line) == ()


def pdf_inputs(*lines: RawLine) -> tuple[list[Source], dict[int, RecognitionPage]]:
    page = RecognitionPage(page_no=1, source="ELECTRONIC", lines=[
        SourceLine(page_no=1, text=line.text, bbox=line.bbox, confidence=1) for line in lines
    ])
    return [Source(1, line.bbox, line.text) for line in lines], {1: page}


@pytest.mark.slow
@pytest.mark.parametrize("box", [OVERLAPPING_BOX, EQUAL_TOP_BOX], ids=["微重叠", "等顶"])
def test_pdf_doubtful_continuation_is_sent_to_original_review(box: Box) -> None:
    sources, pages = pdf_inputs(
        RawLine(1, "未", FIRST_BOX), RawLine(2, "交付 12 件。", box),
    )
    terms = {"交付"}

    material = document_evidence(sources, pages, filename="contract.pdf", terms=terms)
    assert not any(item.matches(terms) for item in material)
    assert needs_manual_preview(sources, pages, filename="contract.pdf", terms=terms)


@pytest.mark.slow
@pytest.mark.parametrize(("head", "tail", "box", "term"), [
    ("未", "达到验收标准。", OVERLAPPING_BOX, "验收标准"),
    ("未", "交付 12 件。", EQUAL_TOP_BOX, "交付"),
    ("未", "达到验收标准。", OVERLAPPING_BOX, "未达到"),
    ("数量 12", "34 件。", ADJACENT_BOX, "1234"),
])
def test_interleaved_column_cannot_prove_a_pdf_boundary(
    head: str, tail: str, box: Box, term: str,
) -> None:
    lines = (
        RawLine(1, head, FIRST_BOX), RawLine(2, "备注。", (0.55, 0.10, 0.70, 0.12)),
        RawLine(3, tail, box),
    )
    sources, pages = pdf_inputs(*lines)
    assert excerpt_proof(tail, box, *lines) == ()
    material = document_evidence(sources, pages, filename="contract.pdf", terms={term})
    assert [item.source.excerpt for item in material] == ["备注。"]
    assert needs_manual_preview(sources, pages, filename="contract.pdf", terms={term})
    assert not needs_manual_preview(sources, pages, filename="contract.pdf", terms={"备注"})


@pytest.mark.slow
@pytest.mark.parametrize(
    ("first", "second", "term"),
    [
        ("验收记录首组数码为 12", "34 件。", "验收记录"),
        ("验收记录英文标签为 ALPHA", "BETA。", "验收记录"),
        ("验收记录首组数码为 12", "34 件。", "1234"),
    ],
    ids=["数码", "英文", "查询推测号码"],
)
def test_pdf_ascii_fragments_do_not_create_a_verified_quote(first: str, second: str, term: str) -> None:
    sources, pages = pdf_inputs(
        RawLine(1, first, SENTENCE_BOX), RawLine(2, second, ADJACENT_BOX),
    )
    terms = {term}

    material = document_evidence(sources, pages, filename="contract.pdf", terms=terms)
    assert not any(item.matches(terms) for item in material)
    assert needs_manual_preview(sources, pages, filename="contract.pdf", terms=terms)


@pytest.mark.slow
@pytest.mark.parametrize(
    ("first", "second", "second_box", "term", "quote"),
    [
        ("另行登记。", "交付 12 件。", OVERLAPPING_BOX, "交付", "交付 12 件。"),
        ("另行登记；", "交付 12 件。", EQUAL_TOP_BOX, "交付", "交付 12 件。"),
        ("未达到", "登记条件；　交付 12 件。", OVERLAPPING_BOX, "交付", "交付 12 件。"),
        ("未交", "付 12 件。", ADJACENT_BOX, "交付", "未交付 12 件。"),
    ],
    ids=["句号", "分号", "同一行的下一完整分句", "同栏断词"],
)
def test_pdf_preserves_proven_sentences(
    first: str, second: str, second_box: Box, term: str, quote: str,
) -> None:
    sources, pages = pdf_inputs(
        RawLine(1, first, FIRST_BOX), RawLine(2, second, second_box),
    )
    terms = {term}

    material = document_evidence(sources, pages, filename="contract.pdf", terms=terms)
    assert [item.source.excerpt for item in material if item.matches(terms)] == [quote]
    assert not needs_manual_preview(sources, pages, filename="contract.pdf", terms=terms)
