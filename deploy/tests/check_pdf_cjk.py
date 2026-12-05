"""检查镜像中的 PDFium 能渲染未嵌入字体的中文并返回实际原框。"""

from io import BytesIO
from pathlib import Path

from app.modules.knowledge.preview import PDF, render_page
from app.modules.knowledge.recognition import inspect_pages
from PIL import Image


def verify() -> None:
    # 单页合成材料含数字及纯中文行，纯数字回退无法通过最后一框的像素检查。
    data = Path(__file__).with_name("nonembedded-cjk.pdf").read_bytes()
    lines = inspect_pages(data, force=False)[1]
    if len(lines) != 4 or not lines[-1].text.endswith("并具备使用条件。"):
        raise RuntimeError("未嵌字中文 PDF 的电子文字层检查失败")
    png, _, content_box = render_page(data, PDF, 1, None)
    left, top, width, height = map(float, content_box.split(","))
    with Image.open(BytesIO(png)) as page:
        ink = page.convert("L").point(
            [255 if value < 128 else 0 for value in range(256)]
        )
        for line in lines:
            x1, y1, x2, y2 = line.bbox
            crop = ink.crop(
                (
                    round((left + x1 * width) * page.width),
                    round((top + y1 * height) * page.height),
                    round((left + x2 * width) * page.width),
                    round((top + y2 * height) * page.height),
                )
            )
            bounds = crop.getbbox()
            if bounds is None or bounds[3] - bounds[1] < 5:
                raise RuntimeError(
                    "未嵌字中文 PDF 的原框内缺少可见字形，请检查镜像中文字体"
                )
    print("未嵌字中文 PDF 的原框和原页渲染检查通过")


if __name__ == "__main__":
    verify()
