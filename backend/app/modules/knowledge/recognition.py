import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from ctypes import c_double, c_void_p, cast
from io import BytesIO
from itertools import pairwise
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from typing import Any, Protocol

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageOps

from app.modules.knowledge.preview import IMAGE_FORMATS, PDF_LOCK
from app.modules.knowledge.review_types import (
    PARAMETER,
    RecognitionPage,
    SourceLine,
    TableCell,
    TableStructure,
    annex_begins_after,
    is_section_boundary,
    last_section_before,
)
from app.modules.knowledge.table_review import same_header

DPI = 144
THREADS = 3
MAX_PAGES = 250
MAX_SCAN_PIXELS = 24_000_000
ALNUM = re.compile(r"[A-Za-z0-9\u3400-\u9fff]")
_LOW_PUNCTUATION = frozenset(".,．，。、")
TABLE_HEAD = re.compile(
    r"序号|(?:货物|设备|产品|物料)?(?:名称|参数)|货物|品名|型号|规格|数量|单位|单价|小计|金额|交货日期|备注"
)


class RecognitionError(Exception):
    pass


class OcrChildError(RecognitionError):
    def __init__(self, diagnostic: str) -> None:
        super().__init__("离线识别引擎运行失败，请检查模型安装与内存")
        self.diagnostic = diagnostic


def run_ocr_child(
    argv: list[str], environment: Mapping[str, str], work: Path, page_count: int,
    *, on_page_count: Callable[[int], None] | None = None,
) -> int:
    tail = bytearray()
    stderr_size = 0
    with subprocess.Popen(
        argv, env=environment, cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    ) as child:
        stderr = child.stderr
        assert stderr is not None

        def drain() -> None:
            nonlocal stderr_size
            while block := stderr.read(4096):
                stderr_size += len(block)
                tail.extend(block)
                del tail[:-4096]

        reader = Thread(target=drain, daemon=True)
        reader.start()
        deadline, completed = monotonic() + 240, 0
        stalled = False
        try:
            while child.poll() is None:
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                progress = len(list(work.glob("*.json")))
                if progress > completed:
                    deadline, completed = monotonic() + 90, progress
                    if on_page_count is not None:
                        on_page_count(completed)
                if child.poll() is None and monotonic() >= deadline:
                    stalled = True
                    break
        finally:
            if child.poll() is None:
                child.kill()
            code = child.wait()
            reader.join(timeout=2)
        if stalled or code not in {0, 3, 4, 5}:
            # 仅保留已知异常类型，stderr 中的原件文字、路径与凭据不进入任务记录。
            markers = ("MemoryError", "RuntimeError", "ImportError", "ModuleNotFoundError",
                       "Segmentation fault", "Killed", "OutOfMemory")
            safe = ",".join(item for item in markers if item.encode() in tail) or "内容已脱敏"
            reason = "处理无进度" if stalled else f"exit={code}"
            raise OcrChildError(
                f"{reason}，已完成 {completed}/{page_count} 页，stderr({stderr_size} 字节): {safe}"
            )
        return code


class OcrProvider(Protocol):
    def recognize_page(
        self,
        original: bytes,
        page_no: int,
        *,
        engine: str,
    ) -> list[dict[str, Any]]: ...


def is_pdf(original: bytes) -> bool:
    return original.startswith(b"%PDF-")


def raster(original: bytes, page_no: int) -> Image.Image:
    if is_pdf(original):
        with PDF_LOCK, pdfium.PdfDocument(original) as document:
            if page_no > len(document):
                raise RecognitionError("原件没有该页")
            with closing(document[page_no - 1]) as page:
                width, height = page.get_size()
                scale = DPI / 72
                if ceil(width * scale) * ceil(height * scale) > MAX_SCAN_PIXELS:
                    raise RecognitionError(f"第 {page_no} 页尺寸超出文字识别限制")
                with closing(page.render(scale=scale)) as bitmap:  # pyright: ignore[reportArgumentType]
                    return bitmap.to_pil().convert("RGB")
    with Image.open(BytesIO(original), formats=list(IMAGE_FORMATS)) as source:
        if page_no > getattr(source, "n_frames", 1):
            raise RecognitionError("原件没有该页")
        source.seek(page_no - 1)
        if source.width * source.height > MAX_SCAN_PIXELS:
            raise RecognitionError(f"第 {page_no} 页尺寸超出文字识别限制")
        image = ImageOps.exif_transpose(source).convert("RGBA")
        image.thumbnail((2600, 2600))
        result = Image.new("RGB", image.size, "white")
        result.paste(image, mask=image.getchannel("A"))
        return result


def stamp_mask(image: Image.Image) -> Image.Image:
    red, green, blue = image.split()
    # 保留较深的红章笔迹，忽略轻微彩噪与接近白色的扫描底色。
    red_green = ImageChops.subtract(red, green).point([0] * 31 + [255] * 225)
    red_blue = ImageChops.subtract(red, blue).point([0] * 31 + [255] * 225)
    return ImageChops.multiply(red_green, red_blue)


def has_overprint_stroke(image: Image.Image) -> bool:
    width, height = image.size
    if width < 96 or height < 16:
        return False
    dark_pixels = image.convert("L").point([1] * 160 + [0] * 96).tobytes()
    # 查找贯穿多个字符的斜向连续笔迹。常规印刷横画与表格边线不触发。
    span = int(width * 0.32)
    for slope in (direction * tilt / 100 for direction in (-1, 1) for tilt in range(16, 33, 2)):
        rises = [(offset, round(slope * offset)) for offset in range(0, span, 2)]
        for top in range(3, height - 2, 2):
            # 纵向裁切只取决于起始行，横向移动时复用采样位置。
            positions = [
                (top + delta) * width + offset
                for offset, delta in rises
                if 1 <= top + delta < height - 1
            ]
            if len(positions) < len(rises) * 0.93:
                continue
            misses_allowed = len(positions) - ceil(len(positions) * 0.92)
            for start in range(0, width - span + 1, 8):
                misses = 0
                for position in positions:
                    center = position + start
                    if (
                        dark_pixels[center - width]
                        or dark_pixels[center]
                        or dark_pixels[center + width]
                    ):
                        continue
                    misses += 1
                    if misses > misses_allowed:
                        break
                else:
                    return True
    return False


def with_stamp_flags(lines: list[SourceLine], image: Image.Image) -> list[SourceLine]:
    mask = stamp_mask(image)
    width, height = mask.size
    for line in lines:
        x1, y1, x2, y2 = line.bbox
        region = (int(x1 * width), int(y1 * height), ceil(x2 * width), ceil(y2 * height))
        box = mask.crop(region)
        line.red_ratio = box.histogram()[255] / (box.width * box.height)
        if re.search(r"\d{2,4}\s*年.{1,15}(?:月|日)", line.text):
            line.crossed_out = has_overprint_stroke(image.crop(region))
    return lines


def page_box(
    page: pdfium.PdfPage, bounds: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    left, bottom, right, top = page.get_bbox()
    x1, y1, x2, y2 = bounds
    x1, x2 = (x1 - left) / (right - left), (x2 - left) / (right - left)
    y1, y2 = (top - y2) / (top - bottom), (top - y1) / (top - bottom)
    match page.get_rotation():
        case 90:
            x1, y1, x2, y2 = 1 - y2, x1, 1 - y1, x2
        case 180:
            x1, y1, x2, y2 = 1 - x2, 1 - y2, 1 - x1, 1 - y1
        case 270:
            x1, y1, x2, y2 = y1, 1 - x2, y2, 1 - x1
    return max(0, x1), max(0, y1), min(1, x2), min(1, y2)


def _adjacent_on_text_baseline(layer: pdfium.PdfTextPage, previous: int, current: int) -> bool:
    def text_object(index: int) -> int | None:
        return cast(pdfium.raw.FPDFText_GetTextObject(layer, index), c_void_p).value

    run = text_object(previous)
    if run is None or any(
        text_object(index) != run or pdfium.raw.FPDFText_IsGenerated(layer, index) != 0
        for index in range(previous + 1, current + 1)
    ):
        return False
    x1, y1, x2, y2 = c_double(), c_double(), c_double(), c_double()
    if not (
        pdfium.raw.FPDFText_GetCharOrigin(layer, previous, x1, y1)
        and pdfium.raw.FPDFText_GetCharOrigin(layer, current, x2, y2)
        and abs(y2.value - y1.value) <= 0.01
    ):
        return False
    # 按字体框估计前进宽度，避免把一个文字对象内的表格间隔当作字距。
    try:
        cells = [layer.get_charbox(index, loose=True) for index in range(previous, current)]
    except pdfium.PdfiumError:
        return False
    advance = sum(right - left for left, _, right, _ in cells)
    return advance > 0 and abs(x2.value - x1.value - advance) <= advance * 0.25


def electronic_lines(page: pdfium.PdfPage, page_no: int) -> list[SourceLine]:
    with closing(page.get_textpage()) as layer:
        text = layer.get_text_range()
        if "�" in text or not ALNUM.search(text):
            return []
        # 位图可能承载独立文字，或只是同一张扫描原页的一块。混合页统一走整页识别。
        if any(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])):
            return []
        lines: list[SourceLine] = []
        chars: list[str] = []
        boxes: list[tuple[float, float, float, float]] = []
        pending_space = False
        previous_index = -1

        def finish() -> None:
            if chars and boxes:
                lines.append(
                    SourceLine(
                        page_no=page_no,
                        text="".join(chars)[:8000],
                        confidence=1,
                        bbox=(
                            min(box[0] for box in boxes),
                            min(box[1] for box in boxes),
                            max(box[2] for box in boxes),
                            max(box[3] for box in boxes),
                        ),
                    )
                )
            chars.clear()
            boxes.clear()

        for index in range(layer.count_chars()):
            char = layer.get_text_range(index, 1)
            if not char or char in "\r\n":
                finish()
                pending_space = False
                continue
            if char.isspace():
                pending_space = True
                continue
            box = page_box(page, layer.get_charbox(index))
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            if boxes:
                previous = boxes[-1]
                # 低标点的字形顶缘偏低，只有字距和文字基线均相邻时才保留在原行。
                if box[0] - previous[2] > 0.045 or (
                    abs(box[1] - previous[1]) > 0.018
                    and not (
                        (char in _LOW_PUNCTUATION or chars[-1] in _LOW_PUNCTUATION)
                        and index - previous_index == (2 if pending_space else 1)
                        and _adjacent_on_text_baseline(layer, previous_index, index)
                    )
                ):
                    finish()
            if pending_space and chars:
                chars.append(" ")
            pending_space = False
            chars.append(char)
            boxes.append(box)
            previous_index = index
        finish()
        return lines


def inspect_pages(original: bytes, *, force: bool) -> dict[int, list[SourceLine]]:
    if is_pdf(original):
        with PDF_LOCK, pdfium.PdfDocument(original) as document:
            if len(document) > MAX_PAGES:
                raise RecognitionError("识别支持每份文件最多 250 页，原件仍可查阅")
            pages: dict[int, list[SourceLine]] = {}
            for number in range(1, len(document) + 1):
                if force:
                    pages[number] = []
                else:
                    with closing(document[number - 1]) as page:
                        pages[number] = electronic_lines(page, number)
    else:
        with Image.open(BytesIO(original), formats=list(IMAGE_FORMATS)) as image:
            count = getattr(image, "n_frames", 1)
        if count > MAX_PAGES:
            raise RecognitionError("识别支持每份文件最多 250 页，原件仍可查阅")
        pages = {number: [] for number in range(1, count + 1)}
    return pages


def electronic_tables(lines: list[SourceLine]) -> list[TableStructure]:
    rows = grouped_rows(lines)
    tables = []
    index = 0
    while index < len(rows):
        header = sorted(rows[index], key=lambda line: line.bbox[0])
        index += 1
        columns = [line.bbox[0] for line in header if TABLE_HEAD.fullmatch(line.text.strip())]
        if len(columns) < 3 or len(columns) != len(header):
            continue
        cells: list[TableCell] = []
        grid: list[list[str]] = []
        bounds = []
        for row in [header, *rows[index:]]:
            if len(row) < 2 or (
                grid and all(TABLE_HEAD.fullmatch(line.text.strip()) for line in row)
            ):
                break
            destinations = [
                min(range(len(columns)), key=lambda col: abs(columns[col] - line.bbox[0]))
                for line in row
            ]
            if len(set(destinations)) != len(row) or any(
                abs(line.bbox[0] - columns[col]) > 0.055
                for line, col in zip(row, destinations, strict=True)
            ):
                break
            if (
                bounds
                and min(line.bbox[1] for line in row) - max(bound[3] for bound in bounds) > 0.08
            ):
                break
            values = [""] * len(columns)
            for line, column in zip(row, destinations, strict=True):
                bounds.append(line.bbox)
                values[column] = line.text.strip()
                cells.append(
                    TableCell(
                        text=line.text,
                        row_start=len(grid),
                        row_end=len(grid) + 1,
                        column_start=column,
                        column_end=column + 1,
                        header=not grid,
                        bbox=line.bbox,
                    )
                )
            grid.append(values)
        if len(grid) >= 2:
            index += len(grid) - 1
            markdown_rows = [[text.replace("|", r"\|") for text in row] for row in grid]
            markdown_rows.insert(1, ["---"] * len(columns))
            tables.append(
                TableStructure(
                    markdown="\n".join("| " + " | ".join(row) + " |" for row in markdown_rows),
                    bbox=(
                        min(b[0] for b in bounds),
                        min(b[1] for b in bounds),
                        max(b[2] for b in bounds),
                        max(b[3] for b in bounds),
                    ),
                    rows=grid,
                    cells=cells,
                )
            )
    return tables


def same_row(line: SourceLine, anchor: SourceLine) -> bool:
    overlap = min(line.bbox[3], anchor.bbox[3]) - max(line.bbox[1], anchor.bbox[1])
    height = min(line.bbox[3] - line.bbox[1], anchor.bbox[3] - anchor.bbox[1])
    return overlap >= height * 0.35


def grouped_rows(lines: list[SourceLine]) -> list[list[SourceLine]]:
    rows: list[list[SourceLine]] = []
    for line in sorted(lines, key=lambda item: (item.bbox[1] + item.bbox[3]) / 2):
        if rows and same_row(line, rows[-1][0]):
            rows[-1].append(line)
        else:
            rows.append([line])
    return rows


def electronic_continuation(
    lines: list[SourceLine],
    previous: TableStructure,
    previous_lines: Sequence[SourceLine] = (),
    inherited_section: str | None = None,
) -> TableStructure | None:
    if annex_begins_after(previous_lines, previous.bbox[3]):
        return None
    prior_parameter = next(
        (cell for cell in reversed(previous.cells) if cell.bbox and PARAMETER.match(cell.text)),
        None,
    )
    if prior_parameter is None or prior_parameter.bbox is None or not previous.rows:
        return None
    prior_number = PARAMETER.match(prior_parameter.text)
    assert prior_number is not None
    count = len(previous.rows[0])
    parameter_column = prior_parameter.column_start
    if parameter_column >= count:
        return None
    locations = {
        cell.column_start: cell.bbox[0]
        for cell in previous.cells
        if cell.bbox and 0 <= cell.column_start < count
    }
    expected = int(prior_number[1]) + 1
    rows: list[list[str]] = []
    cells: list[TableCell] = []
    last_bottom = 0.0
    previous_section = last_section_before(previous_lines, previous.bbox[1]) or inherited_section
    for row in grouped_rows(lines):
        if any(is_section_boundary(line.text, previous_section) for line in row):
            break
        pairs = [
            (line, min(locations, key=lambda col: abs(locations[col] - line.bbox[0])))
            for line in row
        ]
        aligned = [(line, col) for line, col in pairs if abs(locations[col] - line.bbox[0]) <= 0.08]
        parameter_line = next(
            (
                line
                for line, col in aligned
                if col == parameter_column
                and (number := PARAMETER.match(line.text))
                and int(number[1]) == expected
            ),
            None,
        )
        if not rows and parameter_line is None:
            continue
        if rows and (
            min(line.bbox[1] for line in row) - last_bottom > 0.11
            or (parameter_line is None and not any(col < parameter_column for _, col in aligned))
        ):
            break
        if parameter_line is not None:
            expected += 1
        values = [""] * count
        for line, column in aligned:
            if values[column]:
                continue
            values[column] = line.text
            cells.append(
                TableCell(
                    text=line.text,
                    row_start=len(rows),
                    row_end=len(rows) + 1,
                    column_start=column,
                    column_end=column + 1,
                    bbox=line.bbox,
                    header=False,
                )
            )
        rows.append(values)
        last_bottom = max(line.bbox[3] for line in row)
    if not rows:
        return None
    boxes = [cell.bbox for cell in cells if cell.bbox]
    view = [[""] * count, ["---"] * count, *rows]
    return TableStructure(
        markdown="\n".join(
            "| " + " | ".join(value.replace("|", r"\|") for value in row) + " |" for row in view
        ),
        bbox=(
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        ),
        rows=rows,
        cells=cells,
    )


class OfflineOcr:
    def __init__(self, python: Path | None, models: Path | None) -> None:
        self.python = python
        self.models = models

    def recognize_pages(
        self, original: bytes, page_numbers: Iterable[int], *,
        on_page_count: Callable[[int], None] | None = None,
    ) -> list[RecognitionPage]:
        numbers = list(page_numbers)
        if not numbers:
            return []
        if self.python is None or not self.python.is_file():
            raise RecognitionError("离线识别运行环境缺失，请检查 OCR_PYTHON")
        if self.models is None or not self.models.is_dir():
            raise RecognitionError("离线识别模型目录缺失，请检查 OCR_MODELS_DIR")
        # 模型进程只读扫描像素及模型，不继承应用密钥或网络代理。
        with TemporaryDirectory(prefix="makb-recognition-") as temp:
            work = Path(temp)
            for page_no in numbers:
                raster(original, page_no).save(work / f"{page_no}.png")
            environment = {
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LD_LIBRARY_PATH")
                if key in os.environ
            } | {
                "HOME": temp,
                "HF_HOME": str(work / "cache"),
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "HF_HUB_DISABLE_TELEMETRY": "1",
                "OMP_NUM_THREADS": str(THREADS),
                "MKL_NUM_THREADS": str(THREADS),
                "OPENBLAS_NUM_THREADS": str(THREADS),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            native = self.python.absolute().parent.parent / "native"
            if sys.platform.startswith("linux") and native.is_dir():
                roots = [native / "usr/lib", native / "lib"]
                library_dirs = [
                    path
                    for root in roots if root.is_dir()
                    for path in (root, *sorted(root.glob("*-linux-gnu*"))) if path.is_dir()
                ]
                inherited = environment.get("LD_LIBRARY_PATH")
                environment["LD_LIBRARY_PATH"] = os.pathsep.join(
                    [str(path) for path in library_dirs] + ([inherited] if inherited else [])
                )
            code = run_ocr_child(
                    [
                        str(self.python.absolute()),
                        str(Path(__file__).with_name("ocr_process.py")),
                        str(self.models.resolve()),
                        str(work),
                        *(str(number) for number in numbers),
                    ],
                    environment, work, len(numbers), on_page_count=on_page_count,
            )
            if code != 0:
                error = {
                    3: "离线识别版本与冻结组件不符",
                    4: "离线识别模型或字典缺失",
                }.get(code, "离线识别引擎运行失败，请检查模型安装与内存")
                raise RecognitionError(error)
            pages = []
            for page_no in numbers:
                raw = (work / f"{page_no}.json").read_bytes()
                page = RecognitionPage.model_validate_json(raw)
                with Image.open(work / f"{page_no}.png") as image:
                    with_stamp_flags(page.lines, image)
                pages.append(page)
            return pages


def recognize(
    original: bytes,
    force: bool,
    provider: OcrProvider | OfflineOcr,
    *, on_progress: Callable[[int, int], None] | None = None,
) -> list[RecognitionPage]:
    inspected = inspect_pages(original, force=force)
    total = len(inspected)
    pending = [page_no for page_no, lines in inspected.items() if not lines]
    pages: list[RecognitionPage] = []

    def progress(completed: int) -> None:
        if on_progress is not None:
            on_progress(completed, total)

    progress(0)
    for number, lines in inspected.items():
        if not lines:
            continue
        pages.append(RecognitionPage(
            page_no=number,
            source="ELECTRONIC",
            lines=with_stamp_flags(lines, raster(original, number)),
            tables=electronic_tables(lines),
        ))
        progress(len(pages))
    if isinstance(provider, OfflineOcr):
        electronic_count = len(pages)
        pages.extend(provider.recognize_pages(
            original, pending, on_page_count=lambda count: progress(electronic_count + count),
        ))
    else:
        for number in pending:
            raw = provider.recognize_page(original, number, engine="LOCAL_CPU")
            lines = [SourceLine.model_validate(record | {"page_no": number}) for record in raw]
            pages.append(
                RecognitionPage(
                    page_no=number,
                    source="LOCAL_CPU",
                    lines=with_stamp_flags(lines, raster(original, number)),
                )
            )
            progress(len(pages))
    pages.sort(key=lambda page: page.page_no)
    inherited_section = None
    for prior, page in pairwise(pages):
        if not prior.tables or page.page_no != prior.page_no + 1:
            inherited_section = None
            continue
        previous_table = prior.tables[-1]
        previous_section = (
            last_section_before(prior.lines, previous_table.bbox[1]) or inherited_section
        )
        if page.source == "ELECTRONIC" and not page.tables:
            continuation = electronic_continuation(
                page.lines, previous_table, prior.lines, previous_section
            )
            if continuation:
                page.tables.append(continuation)
                inherited_section = previous_section
                continue
        if (
            page.tables
            and same_header(previous_table, page.tables[0])
            and not annex_begins_after(prior.lines, previous_table.bbox[3])
            and not any(
                line.bbox[1] < page.tables[0].bbox[1]
                and is_section_boundary(line.text, previous_section)
                for line in page.lines
            )
        ):
            inherited_section = previous_section
            continue
        inherited_section = None
    return pages
