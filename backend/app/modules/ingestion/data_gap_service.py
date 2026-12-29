from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date

from fastapi import HTTPException, UploadFile
from pydantic import JsonValue
from sqlalchemy import ColumnElement, String, case, cast, delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.infra.raw_warehouse import TRACE, RawFilter, RawWorkspace
from app.modules.ingestion.cde_catalog import CATALOG, CSV_MIME, XLSX_MIME
from app.modules.ingestion.loader_raw import (
    MAX_UPLOAD_BYTES,
    Archive,
    RawGrid,
    discard_revoked_archive,
    parse_upload,
    target_table,
)
from app.modules.ingestion.quality_models import DataGap, DataGapSupplement
from app.modules.ingestion.quality_schemas import GapAtCheck, GapInput, GapPatch
from app.modules.ingestion.quality_schemas import GapView as BaseGapView
from app.modules.ingestion.quality_values import date_value, decimal_value, text_value
from app.modules.system.models import AuditLog, Workspace, utc_now
from app.modules.system.service import audit

RECEIPT = "missing_receipt_date"
ALLOCATION = "missing_production_allocation"
QUALITY_WRITE_KEY = 73572012


@dataclass(frozen=True)
class SupplementSpec:
    table_prefix: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ("note",)

    def table(self, gap_id: int) -> str:
        return f"{self.table_prefix}_{gap_id}"


SUPPLEMENTS = {
    RECEIPT: SupplementSpec("supplement_receipts", ("shipment_no", "signed_date")),
    ALLOCATION: SupplementSpec(
        "supplement_allocations", ("work_order_no", "sales_order_no", "allocated_qty")
    ),
    "custom": SupplementSpec("supplement_custom", ("document_no", "supplement_value")),
}


class GapView(BaseGapView):
    supplement_target_revision: str | None = None


def _target_update_revision(workspace_id: int, gap_id: int | InstrumentedAttribute[int]):
    # 审计记录与改绑同事务提交。比较该世代可拒绝 A → B → A 的旧文件。
    changes = cast(AuditLog.diff["after"]["changed_fields"], String)
    return select(func.coalesce(func.max(AuditLog.id), 0)).where(
        AuditLog.workspace_id == workspace_id,
        AuditLog.resource_id == gap_id,
        AuditLog.action == "ingestion.gap.update",
        changes.contains('"target_table"') | changes.contains('"target_field"'),
    ).scalar_subquery()


def get_gap(
    db: Session, workspace_id: int, gap_id: int, *,
    for_update: bool = False, read_condition: ColumnElement[bool] | None = None,
) -> DataGap:
    query = select(DataGap).where(
        DataGap.workspace_id == workspace_id,
        DataGap.id == gap_id,
        DataGap.deleted_at.is_(None),
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    if read_condition is not None:
        query = query.where(read_condition)
    gap = db.scalar(query)
    if gap is None:
        raise HTTPException(404, "数据缺口不存在")
    return gap


def lock_gap_workspace(db: Session, workspace_id: int) -> None:
    # 与发布和最终放行的工作空间独占锁互斥，保留场景取材期间的共享读取。
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(read=True))


def gap_views(
    db: Session, workspace_id: int, gaps: Sequence[DataGap], *,
    read_condition: ColumnElement[bool] | None = None,
) -> list[GapView]:
    if not gaps:
        return []
    ids = [gap.id for gap in gaps]
    grouped = (
        select(DataGapSupplement.gap_id, func.sum(DataGapSupplement.row_count).label("row_count"))
        .where(
            DataGapSupplement.workspace_id == workspace_id,
            DataGapSupplement.status == "completed",
            DataGapSupplement.gap_id.in_(ids),
        )
        .group_by(DataGapSupplement.gap_id)
        .subquery()
    )
    revision = case(
        (DataGap.gap_type == "custom", _target_update_revision(workspace_id, DataGap.id)),
        else_=None,
    )
    query = (
        select(DataGap, grouped.c.row_count, revision)
        .outerjoin(grouped, DataGap.id == grouped.c.gap_id)
        .where(DataGap.workspace_id == workspace_id, DataGap.id.in_(ids))
        .execution_options(populate_existing=True)
    )
    if read_condition is not None:
        query = query.where(DataGap.deleted_at.is_(None), read_condition)
    views = {
        gap.id: GapView(
            id=gap.id,
            workspace_id=workspace_id,
            title=gap.title,
            gap_type=gap.gap_type,
            affected_scope=gap.affected_scope,
            degradation_strategy=gap.degradation_strategy,
            owner_name=gap.owner_name,
            target_table=gap.target_table,
            target_field=gap.target_field,
            status=gap.status,
            supplement_row_count=row_count or 0,
            supplement_table=SUPPLEMENTS[gap.gap_type].table(gap.id) if row_count is not None else None,
            supplement_target_revision=f"{gap.id}:{version}" if version is not None else None,
        )
        for gap, row_count, version in db.execute(query)
    }
    return [views[gap_id] for gap_id in ids if gap_id in views]


def list_gaps(db: Session, workspace_id: int) -> list[GapView]:
    gaps = db.scalars(
        select(DataGap)
        .where(DataGap.workspace_id == workspace_id, DataGap.deleted_at.is_(None))
        .order_by(DataGap.id.desc())
    ).all()
    return gap_views(db, workspace_id, gaps)


def remediation_gaps(db: Session, workspace_id: int) -> list[GapAtCheck]:
    return [GapAtCheck.model_validate(gap) for gap in db.scalars(
        select(DataGap).where(
            DataGap.workspace_id == workspace_id,
            DataGap.deleted_at.is_(None), DataGap.status != "RESOLVED",
        ).order_by(DataGap.id),
    )]


def create_gap(
    db: Session, context: PermissionContext, payload: GapInput,
    authorize_write: Callable[[], PermissionContext],
) -> GapView:
    result = register_gaps(db, context, [payload], authorize_write=authorize_write)[0]
    db.commit()
    revision = f"{result.id}:0" if result.gap_type == "custom" else None
    return GapView(**result.model_dump(), supplement_target_revision=revision)


def register_gaps(
    db: Session, context: PermissionContext, payloads: list[GapInput],
    *, authorize_write: Callable[[], PermissionContext] | None = None,
) -> list[BaseGapView]:
    workspace_id = context.selected_workspace()
    lock_gap_workspace(db, workspace_id)
    if authorize_write is not None:
        context = authorize_write()
    records = []
    for payload in payloads:
        data = payload.model_dump()
        table, field = _target(db, workspace_id, payload.gap_type, payload.target_table,
                               payload.target_field)
        data.update(target_table=table, target_field=field)
        records.append(DataGap(workspace_id=workspace_id, **data))
    db.add_all(records)
    db.flush()
    for gap in records:
        audit(
            db, context.user_id, workspace_id, "ingestion.gap.create", gap.id,
            after={"status": gap.status, "gap_type": gap.gap_type},
        )
    # MCP 批量登记继续使用原投影，补录目标世代仅由工作台读写回执提供。
    return [
        BaseGapView.model_validate(view.model_dump(exclude={"supplement_target_revision"}))
        for view in gap_views(db, workspace_id, records)
    ]


def _check_repair_target(gap: DataGap, require_unresolved: bool) -> None:
    if require_unresolved and gap.status not in {"OPEN", "IN_PROGRESS"}:
        raise HTTPException(409, "数据缺口已结案，请重新核验")


def update_gap(
    db: Session, context: PermissionContext, gap: DataGap, patch: GapPatch,
    authorize_write: Callable[[], PermissionContext], *, require_unresolved: bool = False,
) -> GapView:
    changes = patch.model_dump(exclude_unset=True)
    if any(value is None for key, value in changes.items() if key not in ("target_table", "target_field")):
        raise HTTPException(422, "缺口信息和状态不能为空")
    workspace_id = context.selected_workspace()
    lock_gap_workspace(db, workspace_id)
    gap = get_gap(db, workspace_id, gap.id, for_update=True)
    context = authorize_write()
    _check_repair_target(gap, require_unresolved)
    if {"target_table", "target_field"} & changes.keys():
        table, field = _target(
            db, workspace_id, gap.gap_type, changes.get("target_table", gap.target_table),
            changes.get("target_field", gap.target_field),
        )
        bound = gap.target_table is not None and gap.target_field is not None
        if (
            (table, field) != (gap.target_table, gap.target_field)
            and db.scalar(select(DataGapSupplement.id).where(
                DataGapSupplement.workspace_id == workspace_id, DataGapSupplement.gap_id == gap.id,
                DataGapSupplement.status.in_(("processing", "completed") if bound else ("processing",)),
            ).limit(1)) is not None
        ):
            raise HTTPException(409, "已登记补录的缺口不能更换目标字段")
        changes.update(target_table=table, target_field=field)
    before = {"status": gap.status, "gap_type": gap.gap_type}
    changed_fields = sorted(name for name, value in changes.items() if getattr(gap, name) != value)
    for key, value in changes.items():
        setattr(gap, key, value)
    after: dict[str, JsonValue] = {"status": gap.status, "gap_type": gap.gap_type}
    if changed_fields:
        after["changed_fields"] = list[JsonValue](changed_fields)
    audit(
        db, context.user_id, gap.workspace_id, "ingestion.gap.update", gap.id,
        before=before,
        after=after,
    )
    db.commit()
    return gap_views(db, gap.workspace_id, [gap])[0]


def delete_gap(
    db: Session, context: PermissionContext, gap: DataGap,
    authorize_write: Callable[[], PermissionContext], *, require_unresolved: bool = False,
) -> None:
    workspace_id = context.selected_workspace()
    lock_gap_workspace(db, workspace_id)
    gap = get_gap(db, workspace_id, gap.id, for_update=True)
    context = authorize_write()
    _check_repair_target(gap, require_unresolved)
    # 台账可撤下，已核实的业务记录及其原件继续随落仓批次留痕。
    gap.deleted_at = utc_now()
    audit(
        db, context.user_id, gap.workspace_id, "ingestion.gap.delete", gap.id,
        before={"status": gap.status, "deleted": False},
        after={"status": gap.status, "deleted": True},
    )
    db.commit()


def validate_supplement(grids: list[RawGrid], gap_type: str) -> list[tuple[str | None, ...]]:
    spec = SUPPLEMENTS[gap_type]
    if len(grids) != 1:
        raise ValueError("请在同一张补录工作表填写数据")
    columns, rows = grids[0]
    if not set(spec.required) <= set(columns) <= set(spec.required + spec.optional):
        raise ValueError("补录列与模板不一致，请下载当前缺口的模板并保留表头")
    if not rows:
        raise ValueError("尚未填写任何补录记录")

    normalized: list[tuple[str | None, ...]] = []
    keys: set[tuple[str, ...]] = set()
    key_fields = spec.required[: 2 if gap_type == ALLOCATION else 1]
    for cells in rows:
        row = dict(zip(columns, cells, strict=True))
        values = {name: text_value(value) for name, value in row.items()}
        if any(not values[key] for key in spec.required):
            raise ValueError("补录记录缺少必填项，请补齐业务单号和对应数据")
        if gap_type == RECEIPT:
            signed_on = date_value(row["signed_date"])
            if signed_on is None:
                raise ValueError("签收日期格式不正确，请填写有效日期，例如 2026-05-17")
            values["signed_date"] = signed_on.isoformat()
        if gap_type == ALLOCATION:
            quantity = decimal_value(row["allocated_qty"])
            if quantity is None or quantity <= 0:
                raise ValueError("分配数量须为大于零的数字")
            values["allocated_qty"] = str(quantity)
        key = tuple(values[name] for name in key_fields)
        if key in keys:
            raise ValueError("同一业务单据在补录文件内重复，请合并后上传")
        keys.add(key)
        normalized.append(tuple(values.get(name) or None for name in spec.required + spec.optional))
    return normalized


def _land_supplement(
    db: Session,
    context: PermissionContext,
    gap: DataGap,
    storage: StorageProvider,
    archive: Archive,
    rows: list[tuple[str | None, ...]],
    refresh_quality: Callable[[RawWorkspace], None],
    authorize_write: Callable[[bool], PermissionContext],
    target_revision: str | None,
    *, require_unresolved: bool,
) -> None:
    workspace_id, gap_id = gap.workspace_id, gap.id
    lock_gap_workspace(db, workspace_id)
    gap = get_gap(db, workspace_id, gap_id, for_update=True)
    authorize_write(True)
    _check_repair_target(gap, require_unresolved)
    if gap.gap_type == "custom":
        revision = db.scalar(select(_target_update_revision(workspace_id, gap_id)))
        if target_revision != f"{gap_id}:{revision}":
            raise HTTPException(409, "补录目标已变更，请重新核对并选择文件")
    spec = SUPPLEMENTS[gap.gap_type]
    columns = spec.required + spec.optional
    batch = DataGapSupplement(workspace_id=workspace_id, gap_id=gap_id, filename=archive.filename)
    db.add(batch)
    db.commit()
    batch_id = batch.id
    relative_key = f"supplements/{gap_id}/{batch_id}/original{archive.extension}"
    key = None
    landing_error = "补录未能落仓，请稍后重试"
    failure_message = landing_error
    try:
        key = storage.put(
            "raw-uploads",
            workspace_id,
            relative_key,
            archive.content,
            content_type=CSV_MIME if archive.extension == ".csv" else XLSX_MIME,
        )
        raw = RawWorkspace(db.connection(), workspace_id)
        raw.lock_writes(QUALITY_WRITE_KEY)
        authorize_write(False)
        # 外部归档期间不持有行锁。补录落仓前重新按工作空间、缺口顺序取锁，持有至提交。
        if require_unresolved:
            lock_gap_workspace(db, workspace_id)
            gap = get_gap(db, workspace_id, gap_id, for_update=True)
            _check_repair_target(gap, require_unresolved)
        raw.land(
            spec.table(gap_id), columns, batch_id, "人工补录", utc_now().replace(tzinfo=None),
            ((row, row[0] or "") for row in rows),
        )
        before = {"status": batch.status, "record_id": batch_id, "row_count": batch.row_count}
        batch.status = "completed"
        batch.storage_key = key
        batch.row_count = len(rows)
        audit(
            db, context.user_id, workspace_id, "ingestion.gap.supplement", gap_id,
            before=before,
            after={"status": batch.status, "record_id": batch_id, "row_count": len(rows)},
        )
        db.flush()
        failure_message = "补录因自动体检失败未保存，请联系管理员检查落仓数据后重试"
        refresh_quality(raw)
        failure_message = landing_error
        if not require_unresolved:
            lock_gap_workspace(db, workspace_id)
            get_gap(db, workspace_id, gap_id, for_update=True)
        authorize_write(True)
        db.commit()
    except Exception as error:
        db.rollback()
        if isinstance(error, HTTPException) and error.status_code in {401, 403, 404, 409}:
            discard_revoked_archive(
                db, storage, workspace_id, relative_key if key is not None else None,
                delete(DataGapSupplement).where(
                    DataGapSupplement.id == batch_id, DataGapSupplement.workspace_id == workspace_id,
                    DataGapSupplement.status == "processing",
                ),
            )
            raise
        try:
            current = db.scalar(
                select(DataGapSupplement)
                .where(
                    DataGapSupplement.workspace_id == workspace_id,
                    DataGapSupplement.gap_id == gap_id,
                    DataGapSupplement.id == batch_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if current is not None and current.status == "completed":
                db.rollback()
                return
            if current is not None and current.status == "processing":
                before = {
                    "status": current.status, "record_id": batch_id, "row_count": current.row_count,
                }
                current.status = "failed"
                current.storage_key = key
                audit(
                    db,
                    context.user_id,
                    workspace_id,
                    "ingestion.gap.supplement_failed",
                    current.gap_id,
                    before=before,
                    after={**before, "status": current.status},
                )
                db.commit()
        except SQLAlchemyError:  # 元数据库不可用时保留初始批次，以便按批次追溯。
            db.rollback()
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(503, failure_message) from None


def upload_supplements(
    db: Session,
    context: PermissionContext,
    gap: DataGap,
    storage: StorageProvider,
    file: UploadFile,
    refresh_quality: Callable[[RawWorkspace], None],
    authorize_write: Callable[[bool], PermissionContext],
    target_revision: str | None,
    *, require_unresolved: bool = False,
) -> GapView:
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not filename or len(filename) > 255 or "\x00" in filename:
        raise HTTPException(422, "请选择有效的补录文件")
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "补录文件不得超过 25 MB，请拆分后再上传")
    try:
        rows = validate_supplement(parse_upload(filename, content), gap.gap_type)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    _land_supplement(
        db, context, gap, storage, Archive(filename, content), rows, refresh_quality,
        authorize_write, target_revision, require_unresolved=require_unresolved,
    )
    return gap_views(db, gap.workspace_id, [gap])[0]


def supplement_targets(db: Session, workspace_id: int) -> dict[int, tuple[str, str]]:
    # 删除缺口仅撤下台账项，已归档的业务补录仍作为复检依据。
    rows = db.execute(
        select(DataGapSupplement.id, DataGap.gap_type, DataGap.id)
        .join(
            DataGap,
            (DataGap.workspace_id == DataGapSupplement.workspace_id)
            & (DataGap.id == DataGapSupplement.gap_id),
        )
        .where(
            DataGapSupplement.workspace_id == workspace_id,
            DataGapSupplement.status == "completed",
            DataGap.gap_type.in_([RECEIPT, ALLOCATION]),
        )
    )
    return {
        batch_id: (gap_type, SUPPLEMENTS[gap_type].table(gap_id))
        for batch_id, gap_type, gap_id in rows.tuples()
    }


def receipt_supplement_dates(
    db: Session, context: PermissionContext, raw: RawWorkspace, shipment_numbers: set[str],
) -> dict[str, date]:
    """按调用方已授权的发货单号读取最近一次成功补录。"""
    if not shipment_numbers:
        return {}
    workspace_id = context.selected_workspace()
    if raw.workspace_id != workspace_id:
        raise ValueError("补录查询不属于当前工作空间")
    sources: dict[str, list[int]] = defaultdict(list)
    for batch, (kind, table) in supplement_targets(db, workspace_id).items():
        if kind == RECEIPT:
            sources[table].append(batch)
    # 补录登记在 DataGapSupplement，与导入台账的 IngestionBatch 分开保存。
    latest: dict[str, tuple[int, date]] = {}
    for table, batches in sources.items():
        for batch, number, value in raw.rows(
            table, ("ingest_batch_id", "shipment_no", "signed_date"), batches,
            relation=RawFilter("shipment_no", shipment_numbers),
        ):
            assert isinstance(batch, int)
            number = text_value(number)
            day = date_value(value)
            if day is not None and (number not in latest or batch >= latest[number][0]):
                latest[number] = batch, day
    return {number: day for number, (_, day) in latest.items()}


def _target(
    db: Session, workspace: int, gap_type: str, table: str | None, field: str | None,
) -> tuple[str | None, str | None]:
    if table is None and field is None:
        return None, None
    error = "自定义缺口须绑定当前工作空间的原始表和有效目标字段"
    if gap_type != "custom" or not table or not field:
        raise HTTPException(422, error)
    table, field = table.strip().casefold(), field.strip().casefold()
    try:
        target_table(table)
    except ValueError:
        raise HTTPException(422, error) from None
    key = next((entry.required_fields[0].field_code for entry in CATALOG
                if f"raw_{entry.table_code}" == table), None)
    raw = RawWorkspace(db.connection(), workspace)
    if (
        not field.isidentifier() or field in (*TRACE, key)
        or field.startswith("__raw_") or table not in raw.layouts
    ):
        raise HTTPException(422, error)
    return table, field


def custom_targets(db: Session, workspace: int) -> dict[tuple[str, str], dict[str, list[int]]]:
    bindings: dict[tuple[str, str], dict[str, list[int]]] = {}
    for gap, batch_id in db.execute(
        select(DataGap, DataGapSupplement.id).outerjoin(
            DataGapSupplement,
            (DataGapSupplement.workspace_id == DataGap.workspace_id)
            & (DataGapSupplement.gap_id == DataGap.id) & (DataGapSupplement.status == "completed"),
        ).where(
            DataGap.workspace_id == workspace, DataGap.gap_type == "custom",
            DataGap.target_table.is_not(None), DataGap.target_field.is_not(None),
            DataGap.deleted_at.is_(None) | DataGapSupplement.id.is_not(None),
        ).order_by(DataGap.id, DataGapSupplement.id),
    ):
        if gap.target_table is None or gap.target_field is None:
            continue
        target = bindings.setdefault((gap.target_table, gap.target_field), {})
        if batch_id is not None:
            target.setdefault(SUPPLEMENTS["custom"].table(gap.id), []).append(batch_id)
    return bindings
