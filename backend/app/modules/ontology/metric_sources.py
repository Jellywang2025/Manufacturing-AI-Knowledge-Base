from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePath

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ontology.access import RULING_READ
from app.modules.ontology.catalog import mapping_view
from app.modules.ontology.facade import read_landed_catalog
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_sources import BatchView, CatalogView
from app.modules.ontology.metric_models import MetricCard
from app.modules.ontology.object_access import object_scope
from app.modules.ontology.object_models import BusinessObject, FormEntry
from app.modules.ontology.object_service import ScopedDefinition, capable, object_definitions
from app.modules.system.models import as_utc
from ontology_core.registry import Capability
from ontology_core.schema import SourceRef
from otc_domain_pack.mapping_schemas import Binding, Draft


@dataclass(frozen=True)
class MetricBinding:
    ref: SourceRef
    batch: BatchView
    columns: tuple[str, ...]


def custom_metric_object(
    db: Session, context: PermissionContext, code: str, *, enabled: bool,
) -> tuple[BusinessObject, ScopedDefinition]:
    pair = db.execute(object_definitions(context, RULING_READ).where(BusinessObject.code == code)).one_or_none()
    if pair is None or (enabled and not pair[0].active):
        raise HTTPException(404, "当前数据范围内找不到启用的业务对象")
    obj, version = pair
    definition = ScopedDefinition.model_validate(version.definition)
    if enabled and not capable(obj, definition, Capability.RulableMetric):
        raise HTTPException(422, "业务对象尚未挂载可裁决指标能力")
    return obj, definition


def _select_bindings(
    warehouse: CatalogView, bindings: Sequence[Binding], columns: Sequence[str], batch_id: int | None,
) -> list[MetricBinding]:
    found: list[MetricBinding] = []
    batches: set[int] = set()
    for binding in sorted(bindings, key=lambda row: row.source.batch_id is None):
        table = warehouse.tables.get(binding.source.table_name)
        if table is None:
            continue
        for batch in table.batches.values():
            if (
                batch.id in batches or batch.row_count == 0
                or batch_id not in (None, batch.id) or binding.source.batch_id not in (None, batch.id)
            ):
                continue
            ref = SourceRef(table_name=binding.source.table_name, batch_id=batch.id, sheet_name=batch.sheet_name)
            batches.add(batch.id)
            physical = tuple(binding.fields.get(column, "") if column != "raw_doc_no" else column for column in columns)
            available = (
                warehouse.columns(ref) if PurePath(batch.filename or "").suffix.lower() in {".xlsx", ".csv"}
                else set(table.columns)
            )
            if set(physical) <= available | {"raw_doc_no"}:
                found.append(MetricBinding(ref, batch, physical))
            elif batch_id is not None:
                raise HTTPException(422, "所选批次缺少该口径所需的已映射属性")
    return found


def _read_rows(
    warehouse: CatalogView, bindings: Sequence[MetricBinding], columns: Sequence[str],
) -> Iterator[Mapping[str, object]]:
    for binding in bindings:
        count = 0
        for row in warehouse.rows(binding.ref, binding.columns):
            count += 1
            yield dict(zip(columns, row, strict=True))
        if count != binding.batch.row_count:
            raise HTTPException(503, "来源批次行数与登记不一致，请核对后重试")


@contextmanager
def metric_facts(
    db: Session, context: PermissionContext, card: MetricCard, object_code: str,
    columns: Sequence[str],
) -> Iterator[tuple[Iterable[Mapping[str, object]], datetime | None, list[dict[str, object]]]]:
    workspace = context.selected_workspace()
    if card.mapping_version_id is None:
        obj, _ = custom_metric_object(db, context, object_code, enabled=False)
        # 已登记事实使用同一业务对象的当前范围，即使表单配置已发生修订。
        rows = db.execute(select(FormEntry.values, FormEntry.created_at).join(
            BusinessObject, BusinessObject.id == FormEntry.object_id,
        ).where(FormEntry.object_id == obj.id, object_scope(context, RULING_READ)).order_by(
            FormEntry.created_at.desc(), FormEntry.id.desc(),
        )).yield_per(1000)
        try:
            first = rows.fetchone()
            if first is None:
                yield (), None, []
            else:
                def read() -> Iterator[Mapping[str, object]]:
                    yield {column: first[0].get(column) for column in columns}
                    for values, _ in rows:
                        yield {column: values.get(column) for column in columns}

                yield read(), as_utc(first[1]), []
        finally:
            rows.close()
        return
    mapping = db.scalar(select(MappingVersion).where(
        MappingVersion.workspace_id == workspace, MappingVersion.id == card.mapping_version_id,
    ))
    if mapping is None:
        raise HTTPException(409, "找不到该卡绑定的原映射")
    draft = Draft.model_validate(mapping_view(mapping).public_draft)
    bindings = [binding for binding in draft.bindings if binding.object == object_code and binding.kind == "main"]
    with read_landed_catalog(db, context, source_tables={binding.source.table_name for binding in bindings}) as warehouse:
        sources = _select_bindings(warehouse, bindings, columns, card.batch_id)
        if not sources:
            raise HTTPException(422, "当前映射没有包含该指标所需属性的已完成批次")
        cutoff = max(as_utc(binding.batch.created_at) for binding in sources)
        evidence = [{"batch_id": binding.batch.id, "source_system": binding.batch.source_system,
                     "filename": binding.batch.filename, "sheet_name": binding.batch.sheet_name} for binding in sources]
        yield _read_rows(warehouse, sources, columns), cutoff, evidence
