"""扫描和复核共用的原文坐标及识别质量字段。"""

from math import isfinite
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from app.modules.system.schemas import Id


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
    from_scan: bool = Field(default=False, exclude=True)
    scan_whole_line: bool = Field(default=False, exclude=True)
    manual: bool = False
