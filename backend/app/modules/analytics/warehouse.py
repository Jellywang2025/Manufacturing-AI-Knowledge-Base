from collections import Counter
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from json import dumps

from sqlalchemy.orm import Session
from sqlglot import exp

from app.core.policy import PermissionContext
from app.modules.analytics.sql_guard import QueryAccess, checked_select, column
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_router import contract_projections, identified_contracts
from app.modules.ontology.mapping_allocations import classifications
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_schemas import Binding, Draft
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.mapping_templates import OBJECTS
from app.modules.ontology.mapping_validation import CONTRACT_PATHS
from app.modules.system.models import DataScope

TRACE = ("ingest_batch_id", "raw_doc_no")
OWNERSHIP = {"department_id", "owner_user_id"}
type ActivityWindow = tuple[str, Callable[[str, object], bool]]
BUSINESS_TZ = timezone(timedelta(hours=8))


def business_event_date(value: object) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        timestamp = (
            value if isinstance(value, datetime) else datetime.fromisoformat(text_value(value))
        )
        if timestamp.utcoffset() is not None:
            timestamp = timestamp.astimezone(BUSINESS_TZ)
        return timestamp.date()
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class ContractRow:
    id: str
    settlement_key: str
    values: dict[str, object]
    unambiguous: bool

    @property
    def signed_on(self) -> date | None:
        return business_event_date(self.values.get("signed_date"))


class AnalyticsWarehouse:
    def __init__(
        self,
        warehouse: Warehouse,
        context: PermissionContext,
        mapping: MappingVersion,
        *,
        day: date | None = None,
    ):
        self.warehouse = warehouse
        self.context = context
        self.mapping = mapping
        self.draft = Draft.model_validate(mapping.public_draft)
        self.day = day

    def bindings(self, object_code: str) -> list[Binding]:
        return [
            binding
            for binding in self.draft.bindings
            if binding.object == object_code
            and binding.kind in {"main", "bridge"}
            and (binding.declared_path is None or binding.declared_path in self.draft.enabled_paths)
        ]

    def scan(
        self,
        binding: Binding,
        columns: Sequence[str],
        *,
        relation: tuple[str, Collection[str]] | None = None,
        within_scope: bool = True,
        identity: bool = False,
        fingerprint: bool = False,
        visible_batches: set[int] | None = None,
        include_future_contracts: bool = False,
    ) -> Iterator[tuple[object, ...]]:
        warehouse = self.warehouse
        table = warehouse.tables.get(binding.source.table_name)
        if table is None or warehouse.raw is None:
            return
        fields = {field for field in binding.fields.values() if field in table.columns}
        if not set(columns) <= fields.union(TRACE):
            return
        batches = tuple(table.batches)
        if binding.source.batch_id is not None:
            batch = table.batches.get(binding.source.batch_id)
            if batch is None or binding.source.sheet_name not in (None, batch.sheet_name):
                return
            batches = (batch.id,)
        if visible_batches is not None:
            batches = tuple(batch_id for batch_id in batches if batch_id in visible_batches)
        relation_column, keys = relation or (None, None)
        if relation_column is not None and relation_column not in fields:
            return
        # 正式合同标识使用完整历史；业务记录和流水关联只采用业务日内的合同。
        day = self.day
        signed_column = (
            binding.fields.get("signed_date")
            if day is not None
            and not identity
            and not include_future_contracts
            and binding.object == "contracts"
            else None
        )
        if signed_column is not None and signed_column in fields:
            columns = (*columns, signed_column)
        else:
            signed_column = None
        projection = exp.select(*(column(name) for name in columns)).from_(
            exp.Table(
                this=exp.to_identifier(binding.source.table_name, quoted=True),
                db=exp.to_identifier("main"),
            )
        )
        access = QueryAccess(
            warehouse.workspace_id,
            binding.source.table_name,
            frozenset(fields.union(TRACE)),
            batches,
            binding.fields.get("department_id")
            if binding.fields.get("department_id") in fields
            else None,
            binding.fields.get("owner_user_id")
            if binding.fields.get("owner_user_id") in fields
            else None,
            relation_column,
            keys,
            within_scope,
            (
                tuple(table.columns)
                if any(name.casefold() == "rowid" for name in table.columns)
                else ()
            )
            if identity
            else None,
            tuple(table.columns) if fingerprint else (),
        )
        result = warehouse.raw.execute(
            checked_select(projection.sql("duckdb"), access, self.context)
        )
        while page := result.fetchmany(2048):
            if day is None or signed_column is None:
                yield from page
            else:
                for row in page:
                    if (signed := business_event_date(row[-1])) is None or signed <= day:
                        yield row[:-1]

    def rows(
        self,
        object_code: str,
        fields: Sequence[str],
        *,
        selectors: Sequence[tuple[Binding, tuple[str, Collection[str]] | None]] | None = None,
        include_source: bool = False,
        respect_related_ownership: bool = False,
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        # 同一有效落仓行可能由多个兼容路径映射，共用同一组事实。
        previous: Counter[tuple[object, ...]] = Counter()
        bindings = (
            [(item, None) for item in self.bindings(object_code)]
            if selectors is None
            else selectors
        )
        for binding, selector in bindings:
            available = self.warehouse.tables.get(binding.source.table_name)
            if available is None:
                continue
            bound = {
                field: binding.fields[field]
                for field in fields
                if field in binding.fields and binding.fields[field] in available.columns
            }
            columns = [*TRACE, *bound.values()]
            seen: Counter[tuple[object, ...]] = Counter()
            for batch, raw_no, *values in self.scan(
                binding,
                columns,
                relation=selector,
                within_scope=selector is None
                or (respect_related_ownership and bool(OWNERSHIP.intersection(binding.fields))),
            ):
                row: dict[str, object] = {field: None for field in fields}
                row.update(zip(bound, values, strict=True))
                identity = (binding.source.table_name, batch, raw_no, *row.values())
                seen[identity] += 1
                if seen[identity] > previous[identity]:
                    if include_source:
                        row.update(zip(TRACE, (batch, raw_no), strict=True))
                    rows.append(row)
            previous |= seen
        return rows

    def joins(self, child: Binding, key: str, parent: str) -> list[Binding]:
        child_key = child.fields.get(key)
        return [
            binding
            for binding in self.bindings(parent)
            if any(
                join.from_table == child.source.table_name
                and join.from_column == child_key
                and join.to_table == binding.source.table_name
                and join.to_column == binding.fields.get(key)
                and (join.path is None or join.path in self.draft.enabled_paths)
                for join in self.draft.joins
            )
        ]

    def usable(self, binding: Binding, required: set[str]) -> bool:
        table = self.warehouse.tables.get(binding.source.table_name)
        if table is None or not required <= binding.fields.keys():
            return False
        if not {binding.fields[key] for key in required} <= set(table.columns):
            return False
        if binding.source.batch_id is None:
            return bool(table.batches)
        batch = table.batches.get(binding.source.batch_id)
        return batch is not None and binding.source.sheet_name in (None, batch.sheet_name)

    def related_rows(
        self,
        child: str,
        parent: str,
        key: str,
        keys: Collection[str],
        required: set[str],
        *,
        other_relation: tuple[str, str] | None = None,
        activity: ActivityWindow | None = None,
    ) -> tuple[list[dict[str, object]], set[str]]:
        selectors = []
        covered: set[str] = set()
        for binding in self.bindings(child):
            if not self.usable(binding, required | {key}):
                continue
            if other_relation and not self.joins(binding, *other_relation):
                continue
            matched = {
                text_value(value)
                for target in self.joins(binding, key, parent)
                if (target_key := target.fields.get(key))
                for (value,) in self.scan(target, (target_key,), relation=(target_key, keys))
            }
            if matched:
                selectors.append((binding, (binding.fields[key], matched)))
                covered.update(matched)
        for binding, (field, matched) in selectors:
            covered.difference_update(self.withheld_keys(binding, field, matched, activity))
        return (
            self.rows(
                child,
                self.object_fields(child),
                selectors=selectors,
                respect_related_ownership=True,
            ),
            covered,
        )

    def related_keys(
        self, object_code: str, key: str, keys: set[str], *, include_future_contracts: bool = False
    ) -> set[str]:
        counts: Counter[str] = Counter()
        for binding in self.bindings(object_code):
            if field := binding.fields.get(key):
                # 只对已获授权的编号探测重复。重复时不把其他部门的流水归入当前对象。
                counts.update(
                    text_value(value)
                    for (value,) in self.scan(
                        binding,
                        (field,),
                        relation=(field, keys),
                        within_scope=False,
                        include_future_contracts=include_future_contracts,
                    )
                )
        return {key for key, count in counts.items() if count == 1}

    def shipment_dates(self, numbers: set[str]) -> list[dict[str, object]]:
        fields = ("shipment_no", "shipped_date")
        selectors = [
            (binding, (binding.fields["shipment_no"], numbers))
            for binding in self.bindings("shipments")
            if self.usable(binding, set(fields))
        ]
        # 只取当前可见出库单号及日期，核对当前业务日内的主记录覆盖。
        return self.rows("shipments", fields, selectors=selectors)

    def enabled_order_contracts(self, keys: set[str]) -> set[str]:
        enabled = CONTRACT_PATHS.intersection(self.draft.enabled_paths)
        default_path = next(iter(enabled)) if len(enabled) == 1 else None
        types = classifications(CONTRACT_PATHS, self.draft.path_values)
        candidates: dict[str, list[str | None]] = {}
        for order_binding in self.bindings("sales_orders"):
            for contract in self.joins(order_binding, "contract_no", "contracts"):
                number_column = contract.fields["contract_no"]
                type_column = contract.fields.get("contract_type")
                fields = (number_column, type_column) if type_column else (number_column,)
                for number, *value in self.scan(
                    contract, fields, relation=(number_column, keys), within_scope=False
                ):
                    # 只核对授权订单所引用的业务路径。关联客户、金额及归属不随订单返回。
                    kind = (
                        types.get(text_value(value[0]))
                        if value
                        else contract.declared_path or default_path
                    )
                    candidates.setdefault(text_value(number), []).append(
                        kind if contract.declared_path in (None, kind) else None
                    )
        return {key for key, kinds in candidates.items() if len(kinds) == 1 and kinds[0] in enabled}

    def withheld_keys(
        self,
        binding: Binding,
        physical_key: str,
        keys: set[str],
        activity: ActivityWindow | None,
    ) -> set[str]:
        if self.context.data_scope == DataScope.ALL or not OWNERSHIP.intersection(binding.fields):
            return set()
        columns = (physical_key,)
        if activity is not None and self.usable(binding, {activity[0]}):
            columns += (binding.fields[activity[0]],)
        counts = []
        for scoped in (False, True):
            counts.append(
                Counter(
                    text_value(value)
                    for value, *event_date in self.scan(
                        binding,
                        columns,
                        relation=(physical_key, keys),
                        within_scope=scoped,
                    )
                    if not event_date
                    or activity is None
                    or activity[1](text_value(value), event_date[0])
                )
            )
        # 仅探测已授权业务号的覆盖，避免读取或汇总受限记录的数量。
        return set(counts[0] - counts[1])

    def detail_rows(
        self,
        object_code: str,
        key: str,
        keys: set[str],
        fields: Sequence[str],
        *,
        activity: ActivityWindow | None = None,
    ) -> tuple[list[dict[str, object]], set[str]]:
        bindings = [
            binding
            for binding in self.draft.bindings
            if binding.object == object_code
            and binding.kind == "detail"
            and self.usable(binding, set(fields) | {key})
            and self.joins(binding, key, object_code)
        ]
        incomplete: set[str] = set()
        for binding in bindings:
            incomplete.update(self.withheld_keys(binding, binding.fields[key], keys, activity))
        covered = keys - incomplete
        selectors = [(binding, (binding.fields[key], covered)) for binding in bindings]
        return (
            self.rows(object_code, fields, selectors=selectors, respect_related_ownership=True),
            incomplete,
        )

    def identity_rows(
        self,
        binding: Binding,
        fields: tuple[str, ...],
        number_column: str,
        number: str,
        visible_batches: set[int] | None,
    ) -> Iterator[tuple[object, ...]]:
        # 只解析已经获准查看的业务号。历史竞争投影只供防止身份串用，不参与计算。
        yield from self.scan(
            binding,
            (*TRACE, *fields),
            relation=(number_column, (number,)),
            within_scope=False,
            identity=True,
            visible_batches=visible_batches,
        )

    def contracts(self, db: Session, number: str | None = None) -> list[ContractRow]:
        enabled = CONTRACT_PATHS.intersection(self.draft.enabled_paths)
        if not enabled:
            return []
        types = classifications(CONTRACT_PATHS, self.draft.path_values)
        visible: dict[str, dict[tuple[object, ...], tuple[dict[str, object], object]]] = {}
        for binding, columns in contract_projections(self.draft):
            default = binding.declared_path or (next(iter(enabled)) if len(enabled) == 1 else None)
            match = (binding.fields["contract_no"], (number,)) if number is not None else None
            for batch, raw_no, witness, *data in self.scan(
                binding, (*TRACE, *columns), relation=match, fingerprint=True
            ):
                physical = dict(zip(columns, data, strict=True))
                values = {field: physical[column] for field, column in binding.fields.items()}
                path = (
                    types.get(text_value(values["contract_type"]))
                    if "contract_type" in values
                    else default
                )
                key = text_value(values["contract_no"])
                if not key or (number is not None and key != number):
                    continue
                if path in enabled and binding.declared_path in (None, path):
                    visible.setdefault(key, {})[
                        (binding.source.table_name, batch, raw_no, *data)
                    ] = (values, witness)

        result = []
        # 同号流水可能关联实际存在但未参与本次裁决的合同，仍要阻断歧义归集。
        unique = self.related_keys("contracts", "contract_no", set(visible))
        for key, items in visible.items():
            # 共享合同台账的身份解析含旧映射冲突消解。业务字段始终来自已裁剪的行。
            identities = identified_contracts(
                db, self.warehouse, self.mapping, self.draft, key, read_rows=self.identity_rows
            )
            if self.day is not None:
                identities = [
                    (original, ident) for original, ident in identities if original.key in items
                ]
            for original, record_id in identities:
                if (visible_row := items.get(original.key)) is not None:
                    values, witness = visible_row
                    source_key = sha256(
                        dumps(
                            [
                                original.table,
                                original.batch,
                                original.source_no,
                                witness,
                                key,
                            ]
                        ).encode()
                    ).hexdigest()
                    result.append(
                        ContractRow(
                            record_id, source_key, values, key in unique and len(identities) == 1
                        )
                    )
        return result

    def object_fields(self, object_code: str) -> tuple[str, ...]:
        return tuple(field.code for field in OBJECTS[object_code].fields)
