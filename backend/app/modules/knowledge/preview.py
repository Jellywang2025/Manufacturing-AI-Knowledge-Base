from io import BytesIO
from math import isfinite
from threading import Lock

import pypdfium2 as pdfium
from fastapi import HTTPException
from PIL import Image, ImageDraw, ImageFont, ImageOps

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


def validate_file(data: bytes) -> str:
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


def stamp(image: Image.Image, user_id: int, username: str | None) -> None:
    # 账号编号在所有部署环境都可绘制，并能通过权限日志追溯到实际账号。
    label = f"UID {user_id}"
    if username and username.isascii() and username.isprintable():
        label = f"{username[:24]} · {label}"
    timestamp = utc_now().strftime("%Y-%m-%d %H:%M UTC")
    font_size = max(20, min(64, image.width // 36))
    font = ImageFont.load_default(size=font_size)
    width = int(max(font.getlength(label), font.getlength(timestamp))) + 4 * font_size
    tile = Image.new("RGBA", (width, 4 * font_size))
    ink = ImageDraw.Draw(tile)
    ink.text((width // 2, font_size), label, font=font, anchor="mt", fill=(31, 41, 55, 116))
    ink.text(
        (width // 2, 2 * font_size + 4),
        timestamp,
        font=font,
        anchor="mt",
        fill=(31, 41, 55, 95),
    )
    tile = tile.rotate(24, expand=True, resample=Image.Resampling.BICUBIC)
    step_x, step_y = width, max(4 * font_size, tile.height // 2)
    start_x = ((image.width - tile.width) // 2) % step_x - step_x
    start_y = ((image.height - tile.height) // 2) % step_y - step_y
    for y in range(start_y, image.height, step_y):
        for x in range(start_x, image.width, step_x):
            image.alpha_composite(tile, (x, y))


def render_page(
    data: bytes,
    media_type: str,
    page_no: int,
    viewer: tuple[int, str | None] | None,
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
    size = (max(400, raster.width), max(144, raster.height)) if viewer else raster.size
    image = Image.new("RGBA", size, "white")
    left = (image.width - raster.width) // 2
    top = (image.height - raster.height) // 2
    image.alpha_composite(raster, (left, top))
    if viewer:
        stamp(image, *viewer)
    rendered = BytesIO()
    image.convert("RGB").save(rendered, format="PNG")
    bounds = (
        left / image.width,
        top / image.height,
        raster.width / image.width,
        raster.height / image.height,
    )
    return rendered.getvalue(), count, ",".join(f"{value:.8f}" for value in bounds)
