"""查证草稿列表用同一落仓目录投影当前原单。"""

from sqlalchemy import case, false, func, literal, or_, select, union_all

from app.infra.raw_warehouse import FINGERPRINT, ROW_NUMBER, RawWorkspace, _encode
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.ingestion.models import IngestionBatch
from app.modules.knowledge.contract_list_queries import mapped_source, trim
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_templates import CONTRACT_PATHS


def landed_batches(workspace: int):
    # 完成是入仓批次的终态。数量随每次发布增加，包括编号较小的延后任务。
    return select(func.count(IngestionBatch.id).label("published"), func.max(IngestionBatch.id).label("latest")).where(
        IngestionBatch.workspace_id == workspace, IngestionBatch.status == "completed",
    )


def projected(source, binding, required, optional):
    if not source.usable(binding, required):
        return None
    catalog = source.warehouse
    available = catalog.tables[binding.source.table_name].columns
    fields = {name: binding.fields[name] for name in required | optional if binding.fields.get(name) in available}
    raw = mapped_source(catalog, binding, tuple(sorted(set(fields.values()))), include_fingerprint=True)
    if raw is None:
        return None
    return raw, {
        name: trim(raw.c[RawWorkspace.quality_field(column)], catalog.postgres, matching=True)
        for name, column in fields.items()
    }


def combined(statements):
    return (statements[0] if len(statements) == 1 else union_all(*statements)).subquery()


def current_orders(source: AnalyticsWarehouse, *, numbers: set[str] | None = None):
    active = source.draft.enabled_paths
    paths = CONTRACT_PATHS.intersection(active)
    codes = classifications(CONTRACT_PATHS, source.draft.path_values)
    sales, parents = [], []
    for binding in source.bindings("sales_orders"):
        candidate = projected(source, binding, {"sales_order_no", "contract_no"}, {"department_id", "owner_user_id"})
        if candidate is None:
            continue
        raw, fields = candidate
        allowed = organization_filters(
            source.context, "department_id" if "department_id" in fields else None,
            "owner_user_id" if "owner_user_id" in fields else None,
        )
        permitted = literal(True) if allowed is None else or_(
            false(), *(fields[entry.field].in_(tuple(map(_encode, entry.values))) for entry in allowed),
        )
        links = []
        for parent in source.joins(binding, "contract_no", "contracts"):
            match = projected(source, parent, {"contract_no"}, {"contract_type"})
            if match is None:
                continue
            material, values = match
            enabled = paths if parent.declared_path is None else paths & {parent.declared_path}
            if "contract_type" in values:
                valid = values["contract_type"].in_([_encode(key) for key, path in codes.items() if path in enabled])
            else:
                valid = literal(parent.declared_path in paths or (parent.declared_path is None and len(paths) == 1))
            links.append(select(material.c.ingest_batch_id).where(
                values["contract_no"] == fields["contract_no"], valid,
            ).correlate(raw).exists())
            parents.append(select(
                values["contract_no"].label("number"), material.c.ingest_batch_id.label("batch"),
                material.c[ROW_NUMBER.value].label("position"),
                literal(parent.source.table_name).label("table_name"),
                case((valid, 1), else_=0).label("valid"),
            ))
        number = fields["sales_order_no"]
        filters = [number != ""]
        if numbers is not None:
            filters.append(number.in_([_encode(key) for key in sorted(numbers)]))
        sales.append(select(
            fields["sales_order_no"].label("number"), fields["contract_no"].label("contract"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            raw.c[FINGERPRINT.value].label("proof"), literal(binding.source.table_name).label("table_name"),
            case((permitted & or_(false(), *links), 1), else_=0).label("permitted"),
        ).where(*filters))
    if not sales or not parents:
        return None

    originals = combined(sales)
    # 多绑定重复投影同一物理行时合并证明。当前任何另一条物理同号均使原单待核。
    order_identity = [originals.c[key] for key in ("number", "contract", "batch", "position", "proof", "table_name")]
    grouped = select(*order_identity, func.max(originals.c.permitted).label("permitted")).group_by(*order_identity).subquery()
    unique = select(grouped, func.count().over(partition_by=grouped.c.number).label("copies")).subquery()
    entries = combined(parents)
    identity = [entries.c[key] for key in ("number", "batch", "position", "table_name")]
    contracts = select(*identity, func.max(entries.c.valid).label("valid")).group_by(*identity).subquery()
    linked = select(contracts.c.number).group_by(contracts.c.number).having(
        func.count() == 1, func.max(contracts.c.valid) == 1,
    ).subquery()
    return select(unique).join(linked, linked.c.number == unique.c.contract).where(
        unique.c.copies == 1, unique.c.permitted == 1,
    ).subquery()
