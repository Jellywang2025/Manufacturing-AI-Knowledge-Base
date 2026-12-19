"""渲染调用方已经授权并准备好的文档数据。"""

import re
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass
from decimal import Decimal
from html import escape
from io import BytesIO
from typing import Literal

from docx import Document
from docx.shared import Inches
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from PIL import Image, ImageDraw, UnidentifiedImageError

type DocumentFormat = Literal["pdf", "docx", "xlsx", "md"]
type Cell = str | int | Decimal | None
type Bars = list[tuple[int, int, int, int, str]]
MEDIA_TYPES: dict[DocumentFormat, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "md": "text/markdown; charset=utf-8",
}
IMAGE_BYTES = 1_500_000
IMAGE_URL_LENGTH = (IMAGE_BYTES // 3) * 4 + 32
BODY_BYTES = IMAGE_URL_LENGTH + 1024
IMAGE_PIXELS = 4_000_000
CHART_WIDTH, CHART_HEIGHT = 700, 200
COLORS = ("#23758c", "#c46b2f", "#737d40", "#6e5a9d")
INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!|.~:\-=])")


class ChartImageError(ValueError):
    pass


class PdfUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class ExportTable:
    columns: tuple[str, ...]
    rows: list[tuple[Cell, ...]]


@dataclass(frozen=True)
class ExportChart:
    categories: list[str]
    series: list[tuple[str, list[Decimal | None]]]
    unit: str
    png: bytes | None = None

    def table(self) -> ExportTable:
        return ExportTable(
            ("分类", *(name for name, _ in self.series)),
            [
                (label, *(data[index] if index < len(data) else None for _, data in self.series))
                for index, label in enumerate(self.categories)
            ],
        )


@dataclass(frozen=True)
class ExportSection:
    title: str
    content: list[str | ExportTable | ExportChart]


@dataclass(frozen=True)
class ExportDocument:
    title: str
    sections: list[ExportSection]


def read_chart_image(data_url: str) -> bytes:
    prefix, sep, body = data_url.partition(",")
    formats = {"data:image/png;base64": "PNG", "data:image/jpeg;base64": "JPEG"}
    if not sep or prefix not in formats or len(data_url) > IMAGE_URL_LENGTH:
        raise ChartImageError("图表须为限额内的 PNG 或 JPEG 图片")
    try:
        raw = b64decode(body, validate=True)
        if len(raw) > IMAGE_BYTES:
            raise ChartImageError("图表图片超出大小限制")
        with Image.open(BytesIO(raw), formats=[formats[prefix]]) as image:
            if (
                image.width * image.height > IMAGE_PIXELS
                or max(image.width, image.height) > 4096
                or getattr(image, "is_animated", False)
            ):
                raise ChartImageError("图表图片尺寸过大或包含多帧")
            rgba = image.convert("RGBA")
            clean = Image.new("RGB", rgba.size, "white")
            clean.paste(rgba, mask=rgba.getchannel("A"))
            result = BytesIO()
            clean.save(result, "PNG")
            return result.getvalue()
    except (Base64Error, UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ChartImageError("无法读取图表图片") from error


def display(value: Cell) -> str:
    return "—" if value is None else INVALID_XML.sub("", str(value))


def _bars(chart: ExportChart) -> tuple[int, Bars]:
    values = [data[: len(chart.categories)] for _, data in chart.series]
    present = [value for series in values for value in series if value is not None]
    high, low = max(present + [Decimal(0)]), min(present + [Decimal(0)])
    scale = high - low or Decimal(1)
    space = (CHART_WIDTH - 36) / max(1, len(chart.categories))
    width = min(36, space * 0.82 / max(1, len(values)))

    def y(value: Decimal) -> int:
        return 8 + round((high - value) / scale * (CHART_HEIGHT - 16))

    axis = y(Decimal(0))
    bars = []
    for series_index, data in enumerate(values):
        for point, value in enumerate(data):
            if value is None:
                continue
            start = round(18 + point * space + space * 0.09 + series_index * width)
            top, bottom = sorted((axis, y(value)))
            bars.append(
                (
                    start,
                    top,
                    max(1, round(width) - 2),
                    max(1, bottom - top),
                    COLORS[series_index % len(COLORS)],
                )
            )
    return axis, bars


def _chart_svg(chart: ExportChart) -> str:
    axis, bars = _bars(chart)
    body = "".join(
        f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{color}"/>'
        for x, y, width, height, color in bars
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CHART_WIDTH} {CHART_HEIGHT}">'
        f'<path d="M 0 {axis} H {CHART_WIDTH}" stroke="#8aa0a7"/>{body}</svg>'
    )


def _chart_png(chart: ExportChart) -> BytesIO:
    image = Image.new("RGB", (CHART_WIDTH, CHART_HEIGHT), "white")
    draw = ImageDraw.Draw(image)
    axis, bars = _bars(chart)
    draw.line((0, axis, CHART_WIDTH, axis), fill="#8aa0a7")
    for x, y, width, height, color in bars:
        draw.rectangle((x, y, x + width, y + height), fill=color)
    stream = BytesIO()
    image.save(stream, "PNG")
    stream.seek(0)
    return stream


def _html_table(table: ExportTable) -> str:
    headers = "".join(f"<th>{escape(name)}</th>" for name in table.columns)
    rows = "".join(
        "<tr>" + "".join(f"<td>{escape(display(value))}</td>" for value in row) + "</tr>"
        for row in table.rows
    )
    return f"<table><thead><tr>{headers}</tr></thead><tbody>{rows}</tbody></table>"


def _pdf(document: ExportDocument) -> bytes:
    # Windows 缺少 Pango 等原生库时，其他导出类型及应用启动仍可使用。
    try:
        from weasyprint import HTML
        from weasyprint.urls import URLFetcher
    except (ImportError, OSError) as error:
        raise PdfUnavailable(
            "PDF 渲染组件不可用，请安装 WeasyPrint 所需的 Pango/GTK 运行库"
        ) from error

    images: set[str] = set()

    class DocumentFetcher(URLFetcher):
        def fetch(self, url, headers=None):
            if url not in images:
                raise ValueError("PDF 不能读取外部资源")
            return super().fetch(url, headers=headers)

    body = [f"<h1>{escape(display(document.title))}</h1>"]
    for section in document.sections:
        body.append(f"<h2>{escape(display(section.title))}</h2>")
        for item in section.content:
            if isinstance(item, ExportTable):
                body.append(_html_table(item))
            elif isinstance(item, ExportChart):
                if item.png is not None:
                    url = "data:image/png;base64," + b64encode(item.png).decode("ascii")
                    images.add(url)
                    body.append(f'<img alt="统计图表" src="{url}">')
                else:
                    body.append(_chart_svg(item))
                body.append(_html_table(item.table()))
            else:
                body.append(f"<p>{escape(display(item))}</p>")
    style = """
    @page { size: A4; margin: 16mm; }
    body { font: 10pt 'WenQuanYi Micro Hei', sans-serif; color: #162a35; overflow-wrap: anywhere; }
    h1 { font-size: 21pt; } h2 { font-size: 13pt; break-after: avoid; color: #245265; }
    p { white-space: pre-wrap; }
    table { border-collapse: collapse; width: 100%; table-layout: fixed; margin: 3mm 0; }
    th, td { border: 0.4pt solid #a7bbbf; text-align: left; padding: 2mm; white-space: pre-wrap; }
    th { background: #e8f0f2; } svg, img { display: block; width: 100%; max-height: 75mm; }
    """
    output = BytesIO()
    HTML(
        string=f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>{style}</style>'
        + "".join(body),
        url_fetcher=DocumentFetcher(allowed_protocols=("data",)),
    ).write_pdf(output)
    return output.getvalue()


def _docx(document: ExportDocument) -> bytes:
    output = Document()
    output.add_heading(display(document.title), 0)
    for section in document.sections:
        output.add_heading(display(section.title), level=1)
        for item in section.content:
            if isinstance(item, str):
                output.add_paragraph(display(item))
                continue
            if isinstance(item, ExportChart):
                output.add_picture(_chart_png(item), width=Inches(6))
                item = item.table()
            table = output.add_table(rows=1, cols=len(item.columns), style="Table Grid")
            for cell, name in zip(table.rows[0].cells, item.columns, strict=True):
                cell.text = display(name)
            for row in item.rows:
                for cell, value in zip(table.add_row().cells, row, strict=True):
                    cell.text = display(value)
    stream = BytesIO()
    output.save(stream)
    return stream.getvalue()


def _xlsx(document: ExportDocument) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "正文"
    chart_sheet = book.create_sheet("统计图表")
    chart_position = 2

    def append(row: tuple[Cell, ...], *, chart_data: bool = False) -> None:
        target = chart_sheet if chart_data else sheet
        target.append(tuple(display(value) if isinstance(value, str) else value for value in row))
        for cell in target[target.max_row]:
            if isinstance(cell.value, str):
                # 强制文本单元格，禁止把受控文本解释为公式或 Excel 错误。
                cell.data_type = "s"

    append((document.title,))
    for section in document.sections:
        append((section.title,))
        for item in section.content:
            if isinstance(item, str):
                append((item,))
            elif isinstance(item, ExportChart):
                chart = item.table()
                append((section.title,), chart_data=True)
                append(chart.columns, chart_data=True)
                first = chart_sheet.max_row
                for row in chart.rows:
                    append(row, chart_data=True)
                if chart.rows and len(chart.columns) > 1:
                    figure = BarChart()
                    figure.title, figure.y_axis.title = section.title, item.unit
                    figure.add_data(
                        Reference(
                            chart_sheet,
                            min_row=first,
                            min_col=2,
                            max_row=chart_sheet.max_row,
                            max_col=len(chart.columns),
                        ),
                        titles_from_data=True,
                    )
                    figure.set_categories(
                        Reference(
                            chart_sheet,
                            min_row=first + 1,
                            min_col=1,
                            max_row=chart_sheet.max_row,
                        )
                    )
                    chart_sheet.add_chart(figure, f"H{chart_position}")
                    chart_position += 16
            else:
                append(item.columns)
                for row in item.rows:
                    append(row)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _markdown(document: ExportDocument) -> bytes:
    def safe(value: Cell) -> str:
        return (
            MD_SPECIAL.sub(r"\\\1", escape(display(value), quote=False))
            .replace("\r", " ")
            .replace("\n", " ")
        )

    lines = [f"# {safe(document.title)}"]
    for section in document.sections:
        lines.extend(("", f"## {safe(section.title)}"))
        for item in section.content:
            lines.append("")
            if isinstance(item, str):
                lines.append(safe(item))
                continue
            if isinstance(item, ExportChart):
                item = item.table()
            lines.append("| " + " | ".join(safe(name) for name in item.columns) + " |")
            lines.append("| " + " | ".join("---" for _ in item.columns) + " |")
            lines.extend(
                "| " + " | ".join(safe(value) for value in row) + " |" for row in item.rows
            )
    return ("\n".join(lines) + "\n").encode("utf-8")


def render(document: ExportDocument, kind: DocumentFormat) -> bytes:
    return {"pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "md": _markdown}[kind](document)
