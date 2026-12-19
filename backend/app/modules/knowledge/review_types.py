import re
from collections.abc import Iterable
from math import isfinite
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import AfterValidator, BaseModel, Field

from app.modules.system.schemas import Id

PARAMETER = re.compile(r"^\s*(\d{1,3})\s*[.、．)）]\s*(\D.+)")
ANNEX_NUMBER = r"(?:[零〇一二三四五六七八九十百千\d]+|(?:(?i:[IVXLCDM]{1,6})|[A-Za-z])(?![A-Za-z]))"
ANNEX_HEADING = re.compile(
    rf"^\s*(?P<kind>附件|附录|附表)\s*(?P<number>{ANNEX_NUMBER}|\(\s*{ANNEX_NUMBER}\s*\))"
)
UNNUMBERED_ANNEX = re.compile(r"^\s*(?:附件|附录|附表)\s*(?::|$)")
ANNEX_CONTINUES = re.compile(r"\s*(?:\(\s*(?:续|续表|接上页)\s*\)|(?:^|\s)(?:续|续表|接上页))\s*$")
SECTION_HEADING = re.compile(
    r"^\s*(?:第\s*[零〇一二三四五六七八九十百千\d]+\s*[篇编章节条款]"
    r"|[一二三四五六七八九十]+、"
    rf"|(?:附件|附录|附表)\s*(?:{ANNEX_NUMBER}|\(\s*{ANNEX_NUMBER}\s*\)|:|$))"
)


def is_section_heading(text: str) -> bool:
    return SECTION_HEADING.match(normalize("NFKC", text)) is not None


def is_section_boundary(text: str, previous_section: str | None) -> bool:
    normalized = normalize("NFKC", text)
    annex = ANNEX_HEADING.match(normalized)
    if annex and previous_section:
        tail = normalized[annex.end() :]
        marker = ANNEX_CONTINUES.search(tail)
        normalized_previous = normalize("NFKC", previous_section)
        previous = ANNEX_HEADING.match(normalized_previous)
        if marker and previous and annex["kind"] == previous["kind"]:
            number = annex["number"].strip("() ").strip().upper()
            if number == previous["number"].strip("() ").strip().upper():
                title = tail[: marker.start()].strip(" :")
                prior_title = ANNEX_CONTINUES.sub("", normalized_previous[previous.end() :]).strip(
                    " :"
                )
                if not title or not prior_title or title == prior_title:
                    return False
    return is_section_heading(text)


def validate_box(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = box
    if not all(isfinite(value) and 0 <= value <= 1 for value in box) or x1 >= x2 or y1 >= y2:
        raise ValueError("原文坐标超出原页")
    return box


class SourceAnchor(BaseModel):
    page_no: Id
    text: str = Field(min_length=1, max_length=8000)
    bbox: Annotated[tuple[float, float, float, float], AfterValidator(validate_box)]


class SourceLine(SourceAnchor):
    confidence: float = Field(ge=0, le=1)
    red_ratio: float = Field(default=0, ge=0, le=1)
    crossed_out: bool = False
    review_required: bool = Field(default=False, exclude_if=lambda required: not required)
    manual: bool = False


def last_section_before(lines: Iterable[SourceLine], y: float) -> str | None:
    heading = max(
        (line for line in lines if line.bbox[1] < y and is_section_heading(line.text)),
        key=lambda line: line.bbox[1],
        default=None,
    )
    return heading.text if heading else None


def annex_begins_after(lines: Iterable[SourceLine], y: float) -> bool:
    return any(
        line.bbox[1] >= y and (ANNEX_HEADING.match(text) or UNNUMBERED_ANNEX.match(text))
        for line in lines
        if (text := normalize("NFKC", line.text))
    )


class TableCell(BaseModel):
    text: str
    row_start: int
    row_end: int
    column_start: int
    column_end: int
    header: bool
    bbox: tuple[float, float, float, float] | None = None


class TableStructure(BaseModel):
    markdown: str
    bbox: tuple[float, float, float, float]
    rows: list[list[str]]
    cells: list[TableCell] = Field(default_factory=list)


class RecognitionPage(BaseModel):
    page_no: int
    source: Literal["ELECTRONIC", "LOCAL_CPU"]
    lines: list[SourceLine]
    tables: list[TableStructure] = Field(default_factory=list)
    elapsed_seconds: float = 0
    peak_memory_bytes: int | None = None


class RecognitionInput(BaseModel):
    force_ocr: bool = False


class VisualInput(BaseModel):
    page_no: Id
    engine: Literal["LOCAL", "CLOUD"] = "LOCAL"


class ReviewDecision(BaseModel):
    item_id: Id
    action: Literal["CONFIRM", "CORRECT", "KEEP_PENDING"]
    value: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    continuation_confirmed: bool | None = None
    goods_owner: str | None = Field(default=None, max_length=120)
    revision: Id | None = None
    source: SourceAnchor | None = None


class BatchDecision(BaseModel):
    items: list[ReviewDecision] = Field(min_length=1, max_length=100)
