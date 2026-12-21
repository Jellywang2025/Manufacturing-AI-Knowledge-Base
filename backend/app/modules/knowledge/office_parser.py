"""用锁定的 Office 轻库抽取正文，预览和识别共享分页及原文坐标。"""

from collections.abc import Iterable, Iterator
from io import BytesIO
from pathlib import Path
from unicodedata import east_asian_width
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from docx import Document as read_word
from docx.opc.exceptions import OpcError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml.etree import LxmlError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pptx import Presentation
from pptx.exc import PackageNotFoundError
from pptx.shapes.base import BaseShape

from app.modules.knowledge.review_types import RecognitionPage, SourceLine

_OFFICE = "application/vnd.openxmlformats-officedocument."
MIME_TYPES = {
    ".docx": _OFFICE + "wordprocessingml.document",
    ".xlsx": _OFFICE + "spreadsheetml.sheet",
    ".pptx": _OFFICE + "presentationml.presentation",
    ".md": "text/markdown",
    ".txt": "text/plain",
}
PAGE_WIDTH = 1100
PAGE_HEIGHT = 1460
PAGE_MARGIN = 45
ROW_HEIGHT = 34
FONT_SIZE = 24
ROW_CAPACITY = 76
ROWS_PER_PAGE = 40
MAX_PAGES = 250
MAX_EXPANDED_BYTES = 80 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 4000
MAX_SHEET_CELLS = 250_000


class OfficeError(ValueError):
    pass


def media_type(filename: str) -> str | None:
    return MIME_TYPES.get(Path(filename).suffix.lower())


def validate_package(original: bytes) -> None:
    with ZipFile(BytesIO(original)) as archive:
        entries = archive.infolist()
        if (
            len(entries) > MAX_ARCHIVE_ENTRIES
            or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES
            or len({item.filename for item in entries}) != len(entries)
            or any(item.flag_bits & 1 for item in entries)
        ):
            raise OfficeError("Office 文件解包后过大、结构无效或已加密")


def word_lines(original: bytes) -> Iterator[str]:
    document = read_word(BytesIO(original))
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            yield block.text
        elif isinstance(block, Table):
            for row in block.rows:
                yield " | ".join(cell.text for cell in row.cells)


def sheet_lines(title: str, values: Iterable[tuple[object, ...]]) -> Iterator[str]:
    yield title
    total = 0
    for row in values:
        total += len(row) + 1
        if total > MAX_SHEET_CELLS:
            raise OfficeError("工作表单元格过多")
        if any(value is not None for value in row):
            yield " | ".join("" if value is None else str(value) for value in row)


def excel_sections(original: bytes) -> Iterator[Iterator[str]]:
    workbook = load_workbook(BytesIO(original), read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in workbook.worksheets:
            if sheet.sheet_state == "visible":
                yield sheet_lines(sheet.title, sheet.values)
    finally:
        workbook.close()


def slide_lines(shapes: Iterable[BaseShape]) -> Iterator[str]:
    from pptx.shapes.autoshape import Shape
    from pptx.shapes.graphfrm import GraphicFrame
    from pptx.shapes.group import GroupShape

    for shape in shapes:
        if isinstance(shape, GroupShape):
            yield from slide_lines(shape.shapes)
        elif isinstance(shape, Shape) and shape.has_text_frame:
            yield shape.text_frame.text
        elif isinstance(shape, GraphicFrame) and shape.has_table:
            for row in shape.table.rows:
                yield " | ".join(cell.text for cell in row.cells)


def sections(original: bytes, kind: str) -> Iterator[Iterable[str]]:
    if kind in {"text/plain", "text/markdown"}:
        text = original.decode("utf-8-sig")
        if any(ord(char) < 32 and char not in "\t\r\n\f" for char in text):
            raise OfficeError("文本包含无效控制字符")
        for part in text.split("\f"):
            yield part.splitlines()
        return
    validate_package(original)
    if kind == MIME_TYPES[".docx"]:
        yield word_lines(original)
    elif kind == MIME_TYPES[".xlsx"]:
        yield from excel_sections(original)
    elif kind == MIME_TYPES[".pptx"]:
        for slide in Presentation(BytesIO(original)).slides:
            yield slide_lines(slide.shapes)
    else:
        raise OfficeError("不支持的 Office 格式")


def wrap_rows(blocks: Iterable[str]) -> Iterator[str]:
    for block in blocks:
        for line in block.expandtabs(4).splitlines() or [""]:
            start = 0
            width = 0
            for index, char in enumerate(line):
                units = 2 if east_asian_width(char) in {"W", "F", "A"} else 1
                if width + units > ROW_CAPACITY:
                    yield line[start:index]
                    start, width = index, 0
                width += units
            yield line[start:]


def office_pages(original: bytes, kind: str) -> list[RecognitionPage]:
    pages: list[RecognitionPage] = []
    try:
        for section in sections(original, kind):
            rows: list[SourceLine] = []
            count = 0
            for index, text in enumerate(wrap_rows(section)):
                row_no = index % ROWS_PER_PAGE
                top = PAGE_MARGIN + row_no * ROW_HEIGHT
                if len(pages) >= MAX_PAGES:
                    raise OfficeError("文档正文超过预览页数上限")
                if text.strip():
                    rows.append(SourceLine(
                        page_no=len(pages) + 1, text=text, confidence=1,
                        bbox=(PAGE_MARGIN / PAGE_WIDTH, top / PAGE_HEIGHT,
                              1 - PAGE_MARGIN / PAGE_WIDTH, (top + FONT_SIZE + 4) / PAGE_HEIGHT),
                    ))
                count = row_no + 1
                if count == ROWS_PER_PAGE:
                    pages.append(RecognitionPage(
                        page_no=len(pages) + 1, source="ELECTRONIC", lines=rows,
                    ))
                    rows = []
            if count != ROWS_PER_PAGE:
                pages.append(RecognitionPage(
                    page_no=len(pages) + 1, source="ELECTRONIC", lines=rows,
                ))
            if len(pages) > MAX_PAGES:
                raise OfficeError("文档正文超过预览页数上限")
    except OfficeError:
        raise
    except (
        BadZipFile, InvalidFileException, KeyError, LxmlError, OpcError, OSError, ParseError,
        PackageNotFoundError, RuntimeError, TypeError, ValueError, AttributeError, IndexError,
    ) as error:
        raise OfficeError("Office 文件损坏、格式不符或文本不是 UTF-8") from error
    if not pages:
        raise OfficeError("文件没有可预览的页面")
    return pages
