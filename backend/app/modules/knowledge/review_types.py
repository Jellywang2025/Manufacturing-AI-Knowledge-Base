from math import isfinite
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

from app.modules.system.schemas import Id


class SourceLine(BaseModel):
    page_no: int
    text: str = Field(min_length=1, max_length=8000)
    bbox: tuple[float, float, float, float]
    confidence: float = Field(ge=0, le=1)
    red_ratio: float = Field(default=0, ge=0, le=1)

    @field_validator("bbox")
    @classmethod
    def valid_box(cls, box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = box
        if not all(isfinite(value) and 0 <= value <= 1 for value in box) or x1 >= x2 or y1 >= y2:
            raise ValueError("识别坐标超出原页")
        return box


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


class BatchDecision(BaseModel):
    items: list[ReviewDecision] = Field(min_length=1, max_length=100)
