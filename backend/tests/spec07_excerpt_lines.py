"""从公开原件详情和识别行给出独立的引文依据。"""

from collections.abc import Mapping
from dataclasses import dataclass
from re import compile

type Box = tuple[float, float, float, float]

_NUMBERED_ARTICLE = compile(r"第[一二三四五六七八九十百千万零〇0-9]+条")
_IDENTIFIER_FIELD = compile(r"[^\s：:]+编号[：:][A-Za-z0-9]+(?:-[A-Za-z0-9]+)+")


@dataclass(frozen=True)
class RawLine:
    position: int
    text: str
    bbox: Box


def _positive_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _box(value: object) -> Box | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if not all(type(edge) in (int, float) for edge in value):
        return None
    left, top, right, bottom = value
    if 0 <= left < right <= 1 and 0 <= top < bottom <= 1:
        return left, top, right, bottom
    return None


def _page_lines(recognition: Mapping[str, object], page_no: object) -> tuple[RawLine, ...]:
    pages = recognition.get("pages")
    if not isinstance(pages, list):
        return ()
    target = [page for page in pages if isinstance(page, dict) and page.get("page_no") == page_no]
    if len(target) != 1 or not _positive_number(target[0].get("page_no")):
        return ()
    entries = target[0].get("lines")
    if not isinstance(entries, list):
        return ()
    lines = []
    for position, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            return ()
        row_page = entry.get("page_no", page_no)
        box = _box(entry.get("bbox"))
        raw = entry.get("text")
        if not _positive_number(row_page) or row_page != page_no:
            return ()
        if box is None or not isinstance(raw, str):
            return ()
        lines.append(RawLine(position, raw, box))
    return tuple(lines)


def _inside(box: Box, region: Box) -> bool:
    left, top, right, bottom = box
    x1, y1, x2, y2 = region
    return x1 <= left < right <= x2 and y1 <= top < bottom <= y2


def _x_overlap(first: Box, second: Box) -> bool:
    return max(first[0], second[0]) < min(first[2], second[2])


def _line_height(first: Box, second: Box) -> float:
    return min(first[3] - first[1], second[3] - second[1])


def _near_below(above: RawLine, below: RawLine) -> bool:
    # 等顶行以原件公开行序识别潜在续文，该行序不足以证明可以跨重叠框拼接。
    first, second = above.bbox, below.bbox
    return (
        _x_overlap(first, second)
        and (first[1], above.position) < (second[1], below.position)
        and second[1] - first[3] <= _line_height(first, second)
    )


def _left_aligned(first: Box, second: Box) -> bool:
    return _x_overlap(first, second) and abs(first[0] - second[0]) <= _line_height(first, second)


def _next_line(lines: tuple[RawLine, ...], first: RawLine, above: RawLine, region: Box) -> RawLine | None:
    # 候选先取公开页序中可能在同栏的下一条，再检查引用框和几何关系。
    below = next((line for line in lines[above.position:] if _x_overlap(above.bbox, line.bbox)), None)
    if below is None or not _inside(below.bbox, region) or not below.text or below.text.isspace():
        return None
    # 可能续行的重叠框不足以证明可安全拼接。
    if below.bbox[1] < above.bbox[3] or not _near_below(above, below):
        return None
    if not _left_aligned(above.bbox, below.bbox) or not _left_aligned(first.bbox, below.bbox):
        return None

    left = min(above.bbox[0], below.bbox[0])
    right = max(above.bbox[2], below.bbox[2])
    for line in lines:
        if line is above or line is below or line.bbox[0] >= right or line.bbox[2] <= left:
            continue
        between_in_order = above.position < line.position < below.position
        between_on_page = line.bbox[1] < below.bbox[1] and above.bbox[3] < line.bbox[3]
        if between_in_order or between_on_page:
            return None
    return below


def _sentence_stop(raw: str, end: int) -> bool:
    if end == 0:
        return False
    last = raw[end - 1]
    if last in "。！？!?；;":
        return True
    if last != "." or end < 2 or raw[end - 2].isdecimal():
        return False
    return end == len(raw) or raw[end].isspace()


def _starts_at_boundary(lines: tuple[RawLine, ...], line: RawLine, offset: int) -> bool:
    prefix = line.text[:offset].rstrip()
    if prefix:
        return _sentence_stop(line.text, len(prefix))
    # 同栏上行若仍有续文，物理折行本身不能证明语句起点。
    article = _NUMBERED_ARTICLE.match(line.text)
    return all(
        _sentence_stop(previous.text, len(previous.text.rstrip()))
        or (article is not None and _IDENTIFIER_FIELD.fullmatch(previous.text) is not None)
        for previous in lines if _near_below(previous, line)
    )


def _ends_at_boundary(lines: tuple[RawLine, ...], line: RawLine, end: int) -> bool:
    return _sentence_stop(line.text, end) or (
        end == len(line.text) and not any(_near_below(line, following) for following in lines)
    )


def _match_at(
    excerpt: str, lines: tuple[RawLine, ...], first: RawLine, offset: int, region: Box,
) -> tuple[RawLine, ...]:
    tail = first.text[offset:]
    if tail.startswith(excerpt):
        return (first,) if _ends_at_boundary(lines, first, offset + len(excerpt)) else ()
    if not excerpt.startswith(tail):
        return ()

    proof = [first]
    remaining = excerpt[len(tail):]
    while remaining:
        below = _next_line(lines, first, proof[-1], region)
        if below is None:
            return ()
        # 只在已证明的物理行边界允许一个排版换行。原行字符逐字匹配。
        text = below.text
        if remaining.startswith("\n") and not (text.startswith(remaining) or remaining.startswith(text)):
            remaining = remaining[1:]
        if not remaining:
            return ()
        proof.append(below)
        if text.startswith(remaining):
            return tuple(proof) if _ends_at_boundary(lines, below, len(remaining)) else ()
        if not remaining.startswith(text):
            return ()
        remaining = remaining[len(text):]
    return ()


def matching_excerpt_lines(
    citation: Mapping[str, object], document: Mapping[str, object], recognition: Mapping[str, object],
) -> tuple[RawLine, ...]:
    """返回唯一、逐字且定位充分的原始行，空结果表示证据不足。"""
    document_id = document.get("id")
    cited_id = citation.get("document_id")
    version = document.get("version")
    if not _positive_number(document_id) or not _positive_number(cited_id) or cited_id != document_id:
        return ()
    if not isinstance(version, str) or not version or citation.get("document_version") != version:
        return ()
    page_no = citation.get("page_no")
    region = _box(citation.get("bbox"))
    excerpt = citation.get("excerpt")
    if not _positive_number(page_no) or region is None or not isinstance(excerpt, str):
        return ()
    if not excerpt or excerpt.isspace():
        return ()

    lines = _page_lines(recognition, page_no)
    proof: tuple[RawLine, ...] = ()
    for line in lines:
        if not _inside(line.bbox, region):
            continue
        for offset, character in enumerate(line.text):
            if character != excerpt[0] or not _starts_at_boundary(lines, line, offset):
                continue
            match = _match_at(excerpt, lines, line, offset, region)
            if match and proof:
                return ()
            if match:
                proof = match
    return proof
