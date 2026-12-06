import sys
from base64 import b64decode
from binascii import Error as Base64Error
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from json import dumps
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request
from mcp.types import Tool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.duckdb_manager import DuckDBManager, validate_workspace_segment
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

MAX_ENCODED_UPLOAD_BYTES = 4 * ((loader_raw.MAX_UPLOAD_BYTES + 2) // 3)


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
    content_base64: str = Field(min_length=1, max_length=MAX_ENCODED_UPLOAD_BYTES, repr=False)

    @field_validator("source_system")
    @classmethod
    def source_without_null(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("来源系统名称无效")
        return value


class RawBatch(Input):
    items: list[RawFile] = Field(min_length=1, max_length=20)
    request_id: UUID | None = Field(
        default=None, description="确需重新导入同一份台账时使用新的请求编号"
    )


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
        "批量落仓 CSV 或 Excel 文件，返回各文件批次。重试同一请求可查询原批次状态",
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


@contextmanager
def lock_landing(manager: DuckDBManager, workspace: int) -> Iterator[None]:
    # HTTP 和 stdio 进程共用同厂落仓目录，进程退出时由操作系统释放锁。
    manager.data_dir.mkdir(parents=True, exist_ok=True)
    path = manager.data_dir / f"{validate_workspace_segment(workspace)}.fde-landing.lock"
    if path.is_symlink():
        raise HTTPException(409, "当前工作空间的落仓锁文件不可用")
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise HTTPException(409, "当前工作空间有落仓请求正在处理，请稍后重试") from None
        yield


def load_files(
    request: Request,
    db: Session,
    context: PermissionContext,
    form: RawBatch,
    authorize_write: Callable[[], None],
    record_completed: Callable[[int], None],
) -> dict[str, Any]:
    inputs: list[tuple[RawFile, loader_raw.Archive, str, list[loader_raw.RawGrid]]] = []
    if sum(len(item.content_base64) for item in form.items) > MAX_ENCODED_UPLOAD_BYTES:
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
    if sum(len(archive.content) for _, archive, _, _ in inputs) > loader_raw.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "单次落仓提交的文件总量不能超过 25 MiB")

    completed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    state = request.app.state
    workspace = context.selected_workspace()
    for index, (item, archive, target, grids) in enumerate(inputs, start=1):
        try:
            authorize_write()
        except (HTTPException, SQLAlchemyError):
            if not completed and not failures:
                raise
            db.rollback()
            failures.extend(
                {"index": item_index, "batch_id": None, "status": "not_started"}
                for item_index in range(index, len(inputs) + 1)
            )
            break
        fingerprint = dumps(
            [
                str(form.request_id) if form.request_id else None,
                archive.filename,
                item.source_system,
                target,
                item.doc_no_column,
                item.sheet_name,
                sha256(archive.content).hexdigest(),
            ],
            ensure_ascii=False,
        )
        request_key = sha256(fingerprint.encode()).hexdigest()
        existing = (
            select(IngestionBatch)
            .where(
                IngestionBatch.workspace_id == workspace,
                IngestionBatch.fde_request_key == request_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        saved = None
        try:
            saved = db.scalar(existing)
            if saved is None or saved.status == "processing":
                batch = (
                    saved
                    if saved is not None
                    else IngestionBatch(
                        workspace_id=workspace,
                        source_system=item.source_system,
                        target_table=target,
                        filename=archive.filename,
                        sheet_name=item.sheet_name,
                        fde_request_key=request_key,
                    )
                )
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
                    record_completed=record_completed,
                    resume_processing=saved is not None,
                )
        except (HTTPException, SQLAlchemyError):
            # 并发重试可能已经登记批次，提交结果未知也可以按工作空间和请求键回查。
            db.rollback()
            try:
                saved = db.scalar(existing)
            except SQLAlchemyError:
                db.rollback()
        if saved is not None and saved.status == "completed":
            completed.append(
                {"index": index, **BatchView.model_validate(saved).model_dump(mode="json")}
            )
        else:
            failures.append(
                {
                    "index": index,
                    "batch_id": saved.id if saved else None,
                    "status": saved.status if saved else "needs_review",
                }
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
    record_completed: Callable[[int], None],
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
        with lock_landing(request.app.state.duckdb_manager, workspace):
            return load_files(request, db, context, form, authorize_write, record_completed)

    checklist = WorkspaceChecklist(
        db, workspace, context.user_id, request.app.state.storage_provider, commit_on_save=False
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
