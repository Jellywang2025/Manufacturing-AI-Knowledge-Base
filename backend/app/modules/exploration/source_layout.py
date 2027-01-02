"""将授权索引映回页内物理区间。一个区间只能进入一条原文，文字相同不代表位置相同。"""

import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import pairwise

from app.modules.knowledge.office_parser import wrap_rows
from app.modules.knowledge.qa_material import Source
from app.modules.knowledge.review_source import SourceLine
from app.modules.knowledge.review_types import RecognitionPage, is_section_heading

type Ranges = dict[tuple[int, int], set[tuple[int, int]]]


@dataclass(frozen=True)
class Passage:
    source: Source
    # 是否与上一段可见原文连续。禁止越过撤回的证据、其他栏或不同页拼接。
    adjacent: bool = False


@dataclass(frozen=True)
class _Segment:
    page: RecognitionPage
    row: int
    start: int
    end: int

    @property
    def line(self) -> SourceLine:
        return self.page.lines[self.row]

    @property
    def text(self) -> str:
        return self.line.text[self.start:self.end]


def _locate(sources: Sequence[Source], pages: dict[int, RecognitionPage]) -> Ranges:
    spans: Ranges = defaultdict(set)
    for source in sources:
        page = pages.get(source.page_no)
        if source.evidence_id is not None or page is None:
            continue
        left, top, right, bottom = source.bbox
        fragments = {part.strip() for part in source.excerpt.splitlines() if part.strip()}
        for row, line in enumerate(page.lines):
            x1, y1, x2, y2 = line.bbox
            if not (left <= x1 <= x2 <= right and top <= y1 <= y2 <= bottom):
                continue
            # 只用在当前授权片段中实际存在的区间。完整行优先于相邻行也出现的短片。
            text = line.text
            if text.strip() in fragments:
                spans[page.page_no, row].add((len(text) - len(text.lstrip()), len(text.rstrip())))
                continue
            for fragment in fragments:
                start = text.find(fragment)
                if start >= 0:
                    spans[page.page_no, row].add((start, start + len(fragment)))
    return spans


def _sentences(text: str, intervals: set[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    # 合并重叠和相接的索引切块，切句后仍以物理位置区分重复的同文。
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            left, right = merged[-1]
            merged[-1] = left, max(end, right)
        else:
            merged.append((start, end))
    for start, end in merged:
        for match in re.finditer(r"[^。！？；]+[。！？；]?", text[start:end]):
            value = match[0].strip()
            if value:
                offset = start + match.start() + len(match[0]) - len(match[0].lstrip())
                yield offset, offset + len(value)


def _segments(sources: Sequence[Source], pages: dict[int, RecognitionPage]) -> Iterator[_Segment]:
    for (number, row), spans in sorted(_locate(sources, pages).items()):
        page = pages[number]
        for start, end in _sentences(page.lines[row].text, spans):
            yield _Segment(page, row, start, end)


def _line_seam(before: _Segment, after: _Segment) -> bool:
    return (
        before.page.page_no == after.page.page_no and after.row == before.row + 1
        and not before.line.text[before.end:].strip() and not after.line.text[:after.start].strip()
    )


def _adjacent(before: _Segment, after: _Segment) -> bool:
    if before.page.page_no == after.page.page_no and before.row == after.row:
        return not after.line.text[before.end:after.start].strip()
    if not _line_seam(before, after):
        return False
    left, top, right, bottom = before.line.bbox
    x1, y1, x2, y2 = after.line.bbox
    # 仅盒子相交不足以证明同栏。适度容许缩进和字形导致的行首差。
    return (y1 >= bottom and left < x2 and x1 < right
            and abs(left - x1) <= max(bottom - top, y2 - y1))


def _crosses_term(before: _Segment, after: _Segment, terms: set[str]) -> bool:
    # 调用方已确认接缝只有空白。用原行区间核对，避免删空白后凭空命中检索词。
    head = before.line.text[before.start:]
    tail = after.line.text[:after.end]
    joined = head + tail
    seam = len(head)
    # 两侧的窗口都短于完整词，命中必定跨过物理行边界。
    return any(
        len(term) > 1 and term in joined[max(0, seam - len(term) + 1):seam + len(term) - 1]
        for term in terms
    )


def _ascii_seam(before: SourceLine, after: SourceLine) -> bool:
    return (re.search(r"[A-Za-z0-9_-]\Z", before.text) is not None
            and re.match(r"[A-Za-z0-9_-]", after.text) is not None)


def _ends_sentence(text: str) -> bool:
    return text.endswith(("。", "！", "？", "；", "!", "?", ";")) or (
        len(text) > 1 and text.endswith(".") and not text[-2].isdecimal()
    )


def _doubtful_pdf_boundary(before: SourceLine, after: SourceLine) -> bool:
    left, top, right, bottom = before.bbox
    x1, y1, x2, y2 = after.bbox
    head, tail = before.text.rstrip(), after.text.lstrip()
    if not head or not tail or _ends_sentence(head):
        return False
    if tail.startswith("#") or is_section_heading(tail) or max(left, x1) >= min(right, x2):
        return False
    if max(top, y1) < min(bottom, y2):
        return True
    # 无排版空白的拉丁字母或数码接缝无法区分断词和两段原文。
    height = max(bottom - top, y2 - y1)
    return (y1 >= bottom and y1 - bottom <= height and abs(left - x1) <= height
            and _ascii_seam(before, after))


def _review_neighbors(part: _Segment) -> Iterator[int]:
    rows = part.page.lines
    line = part.line
    left, _, right, _ = line.bbox
    # 识别行序可能穿插旁栏。只在判定风险时略过旁栏，绝不据此拼接或引入新原文。
    for step, remainder in ((-1, line.text[:part.start]), (1, line.text[part.end:])):
        if remainder.strip():
            continue
        for index in range(part.row + step, -1 if step < 0 else len(rows), step):
            other = rows[index]
            if other.bbox[2] <= left or other.bbox[0] >= right or not other.text.strip():
                continue
            before, after = (other, line) if step < 0 else (line, other)
            if _doubtful_pdf_boundary(before, after):
                yield index
            break


def _wraps(before: _Segment, after: _Segment, office: bool, terms: set[str]) -> bool:
    left, top, right, bottom = before.line.bbox
    x1, y1, x2, y2 = after.line.bbox
    head, tail = before.text, after.text
    if y1 - bottom > max(bottom - top, y2 - y1) or head.endswith(("。", "！", "？", "；")):
        return False
    if is_section_heading(tail) or re.match(r"(?:#|[^：:]{1,10}[:：])", tail):
        return False
    # Office 按原渲染宽度恢复，包括上一行恰好占满后单独留在末行的小片。
    if office:
        original = before.line.text
        return next(wrap_rows((original + after.line.text[0],))) == original
    if before.line.text.lstrip().startswith("#") or is_section_heading(before.line.text):
        return False
    # 表格、跨栏和同高单元交给原页人工核对。
    if any(
        max(min(left, x1), a) < min(max(right, x2), c) and max(top, b) < min(y2, d)
        for a, b, c, d in (table.bbox for table in before.page.tables)
    ):
        return False
    if _ends_sentence(head) or _ascii_seam(before.line, after.line):
        return False
    return _crosses_term(before, after, terms) or head.endswith(("，", "、", "（"))


def passages(
    sources: Sequence[Source], pages: dict[int, RecognitionPage], *,
    office: bool, terms: set[str],
) -> list[Passage]:
    # 已经人工校正的事实有独立锚点，绝不用旧识别值替代。
    result = [Passage(source) for source in sources if source.evidence_id is not None]
    previous = None
    for part in _segments(sources, pages):
        if not office and next(_review_neighbors(part), None) is not None:
            previous = None
            continue
        number, line, text = part.page.page_no, part.line, part.text
        connected = previous is not None and _adjacent(previous, part)
        if connected and previous is not None and previous.row != part.row and _wraps(previous, part, office, terms):
            head = result.pop()
            left, top, right, _ = head.source.bbox
            x1, _, x2, bottom = line.bbox
            combined = (min(left, x1), top, max(right, x2), bottom)
            # 原行两端的接缝已通过连续性检查，仅省去排版换行。
            seam = previous.line.text[previous.end:] + line.text[:part.start]
            excerpt = head.source.excerpt + seam + text
            result.append(Passage(Source(number, combined, excerpt), head.adjacent))
        else:
            result.append(Passage(Source(number, line.bbox, text), connected))
        previous = part
    return result


def unresolved_wrap(
    sources: Sequence[Source], pages: dict[int, RecognitionPage], *,
    office: bool, terms: set[str],
) -> bool:
    """只报告授权相邻片段的疑似命中。此结果不能用作引文、位置或条款缺失判定。"""
    parts = tuple(_segments(sources, pages))
    if not office:
        # 仅两侧都在授权片段内时才能核对跨缝关键词。命中也只提示查看原页。
        starts = {(part.page.page_no, part.row): part for part in parts
                  if not part.line.text[:part.start].strip()}
        for part in parts:
            for row in _review_neighbors(part):
                if not terms or any(term in part.text for term in terms):
                    return True
                following = starts.get((part.page.page_no, row))
                if row > part.row and following is not None and _crosses_term(part, following, terms):
                    return True
    return bool(terms) and any(
        _line_seam(before, after) and _crosses_term(before, after, terms)
        and not (_adjacent(before, after) and _wraps(before, after, office, terms))
        for before, after in pairwise(parts)
    )
