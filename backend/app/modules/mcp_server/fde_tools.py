from base64 import b64decode
from binascii import Error as Base64Error
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, Request
from mcp.types import Tool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.fde_checklist.schemas import ItemInput, ItemPatch, NoteInput
from app.modules.fde_checklist.service import WorkspaceChecklist
from app.modules.ingestion import loader_raw, router_quality
from app.modules.ingestion.data_gap_service import register_gaps
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_models import QualityIssue
from app.modules.ingestion.quality_schemas import GapInput
from app.modules.ingestion.schemas import BatchView
from app.modules.mcp_server.draft_service import DRAFT_TOOLS, PROPOSALS, save_proposal
from app.modules.system.schemas import Id, Input, Label


class QualityQuery(Input):
    run_id: Id | None = None
    issue_id: Id | None = None


class ItemRef(Input):
    item_id: Id


class ChangeItem(ItemRef):
    changes: ItemPatch


class ItemNote(ItemRef, NoteInput):
    pass


class GapBatch(Input):
    items: list[GapInput] = Field(min_length=1, max_length=50)


class RawFile(Input):
    filename: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\\x00]+$")
    source_system: Label
    target_table: str = Field(min_length=1, max_length=128)
    doc_no_column: str | None = Field(default=None, max_length=128)
    sheet_name: str | None = Field(default=None, max_length=31)
    content_base64: str = Field(
        min_length=1, max_length=4 * ((loader_raw.MAX_UPLOAD_BYTES + 2) // 3), repr=False
    )

    @field_validator("source_system")
    @classmethod
    def source_without_null(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("来源系统名称无效")
        return value


class RawBatch(Input):
    items: list[RawFile] = Field(min_length=1, max_length=20)


QUALITY = "fde_quality_query"
ITEM_LIST = "fde_checklist_list"
ITEM_GET = "fde_checklist_get"
ITEM_CREATE = "fde_checklist_create"
ITEM_UPDATE = "fde_checklist_update"
ITEM_DELETE = "fde_checklist_delete"
ITEM_NOTE = "fde_checklist_add_note"
GAP_BATCH = "fde_data_gap_batch"
RAW_BATCH = "fde_raw_load_batch"

CATALOG: dict[str, tuple[type[BaseModel], str]] = {
    QUALITY: (QualityQuery, "查询体检结果，可按体检和异常编号定位原单及字段"),
    ITEM_LIST: (Input, "查看本工作空间的入企治理核对表"),
    ITEM_GET: (ItemRef, "查看单条核对项"),
    ITEM_CREATE: (ItemInput, "新增入企治理核对项"),
    ITEM_UPDATE: (ChangeItem, "编辑核对项、打卡或跳过"),
    ITEM_DELETE: (ItemRef, "删除没有过程附件的核对项，含附件的核对项请在网页处理"),
    ITEM_NOTE: (ItemNote, "给核对项添加内部备注"),
    GAP_BATCH: (GapBatch, "批量登记数据缺口"),
    RAW_BATCH: (
        RawBatch,
        "批量落仓 CSV 或 Excel 文件，每份台账独立记批次，返回已完成和待核对的文件序号",
    ),
    **{
        name: (PROPOSALS[kind][0], f"提出「{PROPOSALS[kind][1]}」草案，返回网页确认入口")
        for name, kind in DRAFT_TOOLS.items()
    },
}


def catalogue() -> list[Tool]:
    return [
        Tool(name=name, description=description, inputSchema=model.model_json_schema())
        for name, (model, description) in CATALOG.items()
    ]


def quality_result(db: Session, workspace: int, form: QualityQuery) -> dict[str, Any]:
    run = router_quality._run(db, workspace, form.run_id)
    if run is None:
        return {"id": None, "issues": []}
    query = select(QualityIssue).where(
        QualityIssue.workspace_id == workspace, QualityIssue.run_id == run.id
    )
    if form.issue_id is not None:
        query = query.where(QualityIssue.id == form.issue_id)
    issues = list(db.scalars(query.order_by(QualityIssue.id)))
    if form.issue_id is not None and not issues:
        raise HTTPException(404, "在该次体检中找不到这项异常")
    return router_quality._view(run, issues).model_dump(mode="json")


def load_files(
    request: Request,
    db: Session,
    context: PermissionContext,
    form: RawBatch,
    authorize_write: Callable[[], None],
) -> dict[str, Any]:
    inputs: list[tuple[RawFile, loader_raw.Archive, str, list[loader_raw.RawGrid]]] = []
    if sum(len(item.content_base64) for item in form.items) > 4 * (
        (loader_raw.MAX_UPLOAD_BYTES + 2) // 3
    ):
        raise HTTPException(413, "单次落仓提交的文件总量不能超过 25 MiB")
    try:
        for item in form.items:
            content = b64decode(item.content_base64, validate=True)
            target = loader_raw.target_table(item.target_table.strip())
            archive = loader_raw.Archive(item.filename, content)
            grids = loader_raw.parse_upload(archive.filename, archive.content, item.sheet_name)
            loader_raw.normalize_rows(grids, item.doc_no_column, excel=archive.extension == ".xlsx")
            inputs.append((item, archive, target, grids))
    except (Base64Error, ValueError):
        raise HTTPException(422, "请检查台账格式、表名和原始单号列") from None

    completed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    state = request.app.state
    for index, (item, archive, target, grids) in enumerate(inputs, start=1):
        try:
            authorize_write()
        except HTTPException:
            if not completed and not failures:
                raise
            failures.extend(
                {"index": item_index, "batch_id": None}
                for item_index in range(index, len(inputs) + 1)
            )
            break
        batch = IngestionBatch(
            workspace_id=context.selected_workspace(),
            source_system=item.source_system,
            target_table=target,
            filename=archive.filename,
            sheet_name=item.sheet_name,
        )
        try:
            saved = loader_raw.land_batch(
                db,
                context,
                state.duckdb_manager,
                state.storage_provider,
                batch,
                grids,
                item.doc_no_column,
                archive,
                authorize_write=authorize_write,
            )
        except HTTPException:
            failures.append({"index": index, "batch_id": batch.id})
        else:
            completed.append(
                {"index": index, **BatchView.model_validate(saved).model_dump(mode="json")}
            )
    return {"items": completed, "failed": failures}


def execute(
    request: Request,
    db: Session,
    context: PermissionContext,
    token_id: int,
    name: str,
    form: BaseModel,
    authorize_write: Callable[[], None],
) -> dict[str, Any]:
    workspace = context.selected_workspace()
    if name in DRAFT_TOOLS:
        proposal = save_proposal(request, db, context, token_id, DRAFT_TOOLS[name], form)
        return proposal.model_dump(mode="json")
    if isinstance(form, QualityQuery):
        return quality_result(db, workspace, form)
    if isinstance(form, GapBatch):
        return {
            "items": [gap.model_dump(mode="json") for gap in register_gaps(db, context, form.items)]
        }
    if isinstance(form, RawBatch):
        return load_files(request, db, context, form, authorize_write)

    checklist = WorkspaceChecklist(
        db, workspace, context.user_id, request.app.state.storage_provider
    )
    if name == ITEM_LIST:
        return checklist.checklist().model_dump(mode="json")
    if isinstance(form, ItemInput):
        return checklist.create_item(form).model_dump(mode="json")
    if isinstance(form, ChangeItem):
        return checklist.update_item(form.item_id, form.changes).model_dump(mode="json")
    if isinstance(form, ItemNote):
        return checklist.create_note(form.item_id, form.content).model_dump(mode="json")
    if isinstance(form, ItemRef):
        if name == ITEM_DELETE:
            checklist.delete_item(form.item_id, allow_attachments=False)
            return {"id": form.item_id, "deleted": True}
        return checklist.item(form.item_id).model_dump(mode="json")
    raise HTTPException(403, "治理工具不可用")
