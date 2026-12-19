from functools import lru_cache
from io import BytesIO
from math import isfinite
from pathlib import Path
from threading import Lock

import pypdfium2 as pdfium
from fastapi import HTTPException
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.modules.knowledge import office_parser
from app.modules.knowledge.service import NO_STORE
from app.modules.system.models import utc_now

PDF = "application/pdf"
IMAGE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "TIFF": "image/tiff"}
MAX_EDGE = 2048
MAX_IMAGE_PIXELS = 40_000_000
# PDFium 在同一进程内要求串行调用，不同文档也不能同时进入原生渲染器。
PDF_LOCK = Lock()


def invalid_file() -> HTTPException:
    return HTTPException(422, "请选择可打开的 PDF、JPG、PNG 或 TIFF 文件", headers=NO_STORE)


def validate_file(data: bytes, filename: str = "") -> str:
    kind = office_parser.media_type(filename)
    if kind is not None:
        try:
            office_parser.office_pages(data, kind)
        except office_parser.OfficeError as error:
            raise HTTPException(422, str(error), headers=NO_STORE) from None
        return kind
    try:
        if data.startswith(b"%PDF-"):
            with PDF_LOCK, pdfium.PdfDocument(data) as document:
                if len(document) < 1:
                    raise invalid_file()
                return PDF
        with Image.open(BytesIO(data), formats=list(IMAGE_FORMATS)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise HTTPException(413, "图片尺寸过大", headers=NO_STORE)
            media_type = IMAGE_FORMATS[str(image.format)]
            image.verify()
            return media_type
    except (pdfium.PdfiumError, OSError, ValueError, Image.DecompressionBombError):
        raise invalid_file() from None


def raster_page(data: bytes, media_type: str, page_no: int) -> tuple[Image.Image, int]:
    if media_type in office_parser.MIME_TYPES.values():
        return office_raster_page(data, media_type, page_no)
    if media_type == PDF:
        with PDF_LOCK, pdfium.PdfDocument(data) as document:
            count = len(document)
            if page_no > count:
                raise HTTPException(404, "该页不存在", headers=NO_STORE)
            page = document[page_no - 1]
            width, height = page.get_size()
            if not all(isfinite(value) and value > 0 for value in (width, height)):
                raise ValueError("页面尺寸无效")
            scale = min(3.0, MAX_EDGE / max(width, height))
            if min(width, height) * scale < 1:
                raise ValueError("页面尺寸无效")
            # PDFium 的 Python API 接受小数缩放，类型推断只读取整数默认值。
            bitmap = page.render(scale=scale, rev_byteorder=True)  # pyright: ignore[reportArgumentType]
            try:
                return bitmap.to_pil().convert("RGBA"), count
            finally:
                bitmap.close()
    with Image.open(BytesIO(data), formats=list(IMAGE_FORMATS)) as source:
        count = getattr(source, "n_frames", 1)
        if page_no > count:
            raise HTTPException(404, "该页不存在", headers=NO_STORE)
        source.seek(page_no - 1)
        if source.width * source.height > MAX_IMAGE_PIXELS:
            raise ValueError("页面尺寸过大")
        image = ImageOps.exif_transpose(source)
        image.thumbnail((MAX_EDGE, MAX_EDGE))
        return image.convert("RGBA"), count


@lru_cache(maxsize=1)
def chinese_font_path() -> Path:
    candidates = (
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("C:/Windows/Fonts/msyh.ttc"),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise HTTPException(503, "中文预览字体缺失，请联系管理员", headers=NO_STORE)


def office_raster_page(data: bytes, media_type: str, page_no: int) -> tuple[Image.Image, int]:
    pages = office_parser.office_pages(data, media_type)
    if not 1 <= page_no <= len(pages):
        raise HTTPException(404, "该页不存在", headers=NO_STORE)
    width, height = office_parser.PAGE_WIDTH, office_parser.PAGE_HEIGHT
    image = Image.new("RGBA", (width, height), "white")
    ink = ImageDraw.Draw(image)
    font_path = chinese_font_path()
    font = ImageFont.truetype(font_path, size=office_parser.FONT_SIZE)
    available = width - 2 * office_parser.PAGE_MARGIN
    for line in pages[page_no - 1].lines:
        x, y = line.bbox[:2]
        length = font.getlength(line.text)
        line_font = font
        if length > available:
            line_font = ImageFont.truetype(font_path, max(1, int(font.size * available / length)))
        ink.text((x * width, y * height), line.text, font=line_font, fill="#142234", anchor="lt")
    return image, len(pages)


def watermark_lines(label: str, font: ImageFont.FreeTypeFont, limit: float) -> list[str]:
    lines = []
    start = 0
    for index, _ in enumerate(label):
        if index > start and font.getlength(label[start:index + 1]) > limit:
            lines.append(label[start:index])
            start = index
    lines.append(label[start:])
    return lines


def watermark_tile(width: int, user_id: int, username: str, display_name: str | None) -> Image.Image:
    # 显示现有员工账号与内部 UID，供授权管理员核对审计记录。
    username = "".join(char for char in username if char.isprintable())
    name = "".join(char for char in (display_name or "") if char.isprintable()) or username
    labels = (
        name,
        f"账号 {username} · UID {user_id}",
        utc_now().strftime("%Y-%m-%d %H:%M UTC"),
    )
    font_size = max(16, min(36, width // 36))
    font = ImageFont.truetype(chinese_font_path(), size=font_size)
    lines = [line for label in labels for line in watermark_lines(label, font, width * 0.75)]
    tile_width = int(max(font.getlength(line) for line in lines)) + 2 * font_size
    row_height = font_size + 5
    tile = Image.new("RGBA", (tile_width, len(lines) * row_height + 2 * font_size))
    ink = ImageDraw.Draw(tile)
    for index, line in enumerate(lines):
        ink.text(
            (tile_width // 2, font_size + index * row_height), line, font=font,
            anchor="mt", fill=(31, 41, 55, 137),
        )
    return tile.rotate(24, expand=True, resample=Image.Resampling.BICUBIC)


def stamp(image: Image.Image, tile: Image.Image) -> None:
    step_x, step_y = tile.size
    start_x = ((image.width - tile.width) // 2) % step_x - step_x
    start_y = ((image.height - tile.height) // 2) % step_y - step_y
    for y in range(start_y, image.height, step_y):
        for x in range(start_x, image.width, step_x):
            image.alpha_composite(tile, (x, y))


def render_page(
    data: bytes,
    media_type: str,
    page_no: int,
    viewer: tuple[int, str, str | None] | None,
    *,
    max_edge: int | None = None,
) -> tuple[bytes, int, str]:
    try:
        raster, count = raster_page(data, media_type, page_no)
    except (pdfium.PdfiumError, OSError, ValueError, Image.DecompressionBombError):
        raise HTTPException(422, "此页暂时无法预览", headers=NO_STORE) from None
    if max_edge is not None:
        raster.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    # 输出新生成的像素，丢弃源文件中的附件、元数据和文档脚本。
    size = raster.size
    tile = None
    if viewer is not None:
        width = max(400, raster.width)
        tile = watermark_tile(width, *viewer)
        size = max(width, tile.width), max(144, raster.height, tile.height)
    image = Image.new("RGBA", size, "white")
    left = (image.width - raster.width) // 2
    top = (image.height - raster.height) // 2
    image.alpha_composite(raster, (left, top))
    if tile is not None:
        stamp(image, tile)
    rendered = BytesIO()
    image.convert("RGB").save(rendered, format="PNG")
    bounds = (
        left / image.width,
        top / image.height,
        raster.width / image.width,
        raster.height / image.height,
    )
    return rendered.getvalue(), count, ",".join(f"{value:.8f}" for value in bounds)
