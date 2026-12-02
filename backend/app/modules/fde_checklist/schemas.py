from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.modules.fde_checklist.models import ItemStatus
from app.modules.fde_checklist.templates import Stage, ToolPath
from app.modules.system.schemas import Input

# SQLite 与 PostgreSQL 使用同一输入约束，拒绝数据库文本不支持的空字符。
TextWithoutNull = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
Title = Annotated[
    TextWithoutNull, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)
]
Guide = Annotated[TextWithoutNull, StringConstraints(strip_whitespace=True, max_length=16_000)]
SortOrder = Annotated[int, Field(ge=0, le=2_147_483_647)]
NoteText = Annotated[
    TextWithoutNull, StringConstraints(strip_whitespace=True, min_length=1, max_length=16_000)
]


class ItemInput(Input):
    stage_code: Stage
    title: Title
    guide: Guide = ""
    tool_path: ToolPath | None = None
    sort_order: SortOrder = 0


class ItemPatch(Input):
    stage_code: Stage | None = None
    title: Title | None = None
    guide: Guide | None = None
    tool_path: ToolPath | None = None
    sort_order: SortOrder | None = None
    status: ItemStatus | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        fields: Mapping[str, object] = self.model_dump(exclude_unset=True)
        if not fields or any(value is None for key, value in fields.items() if key != "tool_path"):
            raise ValueError("请提供要修改的核对项字段")
        return self


class NoteInput(Input):
    content: NoteText


class ItemView(BaseModel):
    id: int
    workspace_id: int
    stage_code: Stage
    stage_name: str
    title: str
    guide: str
    tool_path: str | None
    status: ItemStatus
    completed_by: int | None
    completed_by_name: str | None
    completed_at: datetime | None
    sort_order: int
    note_count: int
    attachment_count: int
    deletion_pending: bool


class Progress(BaseModel):
    total: int
    completed: int
    skipped: int
    progress: int


class StageProgress(Progress):
    stage_code: Stage
    stage_name: str


class Summary(Progress):
    stages: list[StageProgress]


class ChecklistView(BaseModel):
    items: list[ItemView]
    summary: Summary


class NoteView(BaseModel):
    id: int
    workspace_id: int
    item_id: int
    item_title: str
    content: str
    created_by: int | None
    author_name: str | None
    created_at: datetime
    updated_at: datetime | None


class AttachmentView(BaseModel):
    id: int
    workspace_id: int
    item_id: int
    item_title: str
    filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    created_at: datetime
    deletion_pending: bool


class ArchiveView(BaseModel):
    notes: list[NoteView]
    attachments: list[AttachmentView]
