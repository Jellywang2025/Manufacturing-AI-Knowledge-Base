"""合同台账列表的数据库投影。身份仍由原投影与冲突消解逻辑判定。"""

from datetime import date
from functools import cache
from re import escape
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Date,
    Integer,
    Numeric,
    Text,
    case,
    cast,
    false,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import Select, Subquery

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import _ESCAPE, FINGERPRINT, ROW_NUMBER, RawWorkspace, _decode, _encode
from app.modules.ingestion.quality_values import business_event_date, date_value
from app.modules.knowledge.contract_projection_service import (
    contract_projections,
    main_bindings,
    settlement_key,
)
from app.modules.knowledge.review_extraction import normalized
from app.modules.ontology.facade import read_landed_catalog
from app.modules.ontology.mapping_sources import CatalogView
from app.modules.system.models import DataScope
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_schemas import Binding, Draft
from otc_domain_pack.mapping_templates import CONTRACT_PATHS


def contract_warehouse(db: Session, context: PermissionContext, draft: Draft):
    # 历史中的合同与结算只依赖生效映射涵盖的合同表及客户主表。
    bindings = [binding for binding, _ in contract_projections(draft)]
    bindings.extend(main_bindings(draft, "customers", {"customer_no", "customer_name"}))
    tables = {binding.source.table_name for binding in bindings}
    return read_landed_catalog(db, context, source_tables=tables)


def mapped_source(
    warehouse: CatalogView, binding: Binding, fields: tuple[str, ...], *, include_fingerprint: bool = False,
):
    return warehouse.quality_projection(binding.source, fields, include_fingerprint=include_fingerprint)


def prepare_sqlite(warehouse: CatalogView) -> None:
    warehouse.register_sqlite_function(
        "contract_iso_day", 1,
        lambda value: day.isoformat() if (day := date_value(value)) else None,
    )
    warehouse.register_sqlite_function(
        "contract_business_day", 1,
        lambda value: day.isoformat() if (day := business_event_date(value)) else None,
    )
    warehouse.register_sqlite_function(
        "contract_normalize", 1,
        lambda value: normalized(value) if value is not None else None,
    )
    warehouse.register_sqlite_function("contract_settlement_key", 5, settlement_key)
    warehouse.register_sqlite_function(
        "contract_fold", 1,
        lambda value: value.casefold() if value is not None else None,
    )


def customer_projection(warehouse: CatalogView, draft: Draft, *, postgres: bool):
    branches = []
    for binding in main_bindings(draft, "customers", {"customer_no", "customer_name"}):
        code_col, name_col = (binding.fields[key] for key in ("customer_no", "customer_name"))
        source = mapped_source(warehouse, binding, tuple(dict.fromkeys((code_col, name_col))))
        if source is None:
            continue
        code = trim(source.c[RawWorkspace.quality_field(code_col)], postgres)
        name = source.c[RawWorkspace.quality_field(name_col)]
        name = (
            trim(func.normalize(name, literal_column("NFKC")), postgres)
            if postgres else func.contract_normalize(name)
        )
        branches.append(select(code.label("code"), func.coalesce(name, "").label("name")))
    if not branches:
        return None
    source = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()
    return (
        select(source.c.code, func.min(source.c.name).label("name"))
        .group_by(source.c.code)
        .having(func.count(func.distinct(source.c.name)) == 1, func.min(source.c.name) != "")
        .subquery()
    )


def trim(expression: Any, postgres: bool, *, matching: bool = False):
    # 与 RawWorkspace.matching_rows 的空白字符口径一致，日期与客户使用 Python strip 口径。
    codepoints = (32, 160, 5760, *range(8192, 8203), 8239, 8287, 12288)
    if not matching:
        codepoints += (*range(9, 14), *range(28, 32), 133, 8232, 8233)
    spaces = "".join(map(chr, codepoints))
    if not postgres:
        return func.trim(expression, spaces)
    # PostgreSQL 使用 UTF-8。常见的 ASCII 单号和分类只需要检查 ASCII 空白。
    ascii_spaces = "".join(space for space in spaces if space.isascii())
    return case(
        (func.octet_length(expression) == func.length(expression), func.btrim(expression, ascii_spaces)),
        else_=func.btrim(expression, spaces),
    )


def iso_time_parts(value: Any) -> tuple[Any, Any, Any]:
    digits = func.rpad(func.replace(value, ":", ""), 6, "0")
    hour, minute, second = (cast(func.substr(digits, start, 2), Integer) for start in (1, 3, 5))
    return hour, minute, second


def fractional_seconds(value: Any):
    # Python 保留最多六位小数。
    return cast(func.concat("0.", func.left(value, 6)), Numeric)


def signed_day(expression: Any, *, postgres: bool, business: bool = False):
    if not postgres:
        parser = func.contract_business_day if business else func.contract_iso_day
        return parser(expression)

    value = trim(expression, postgres)
    # 逐层只解析一次。关联标量子查询保留外层原单身份，避免日期与时区表达式在每次引用时成倍展开。
    raw = select(value.label("v")).correlate_except(None).offset(0).subquery()
    calendar_match = cast(func.regexp_match(
        raw.c.v, r"^([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8})(.*)$",
    ), ARRAY(Text))
    week_match = cast(func.regexp_match(
        raw.c.v, r"^([0-9]{4})(-?)W(0[1-9]|[1-4][0-9]|5[0-3])(?:\2([1-7])(?![0-9]))?(.*)$",
    ), ARRAY(Text))
    parsed = select(calendar_match.label("iso"), week_match.label("week")).offset(0).subquery()
    date_parts, week_parts = parsed.c.iso, parsed.c.week
    calendar = func.regexp_replace(date_parts[1], r"^([0-9]{4})([0-9]{2})([0-9]{2})$", r"\1-\2-\3")
    week_text = func.concat(week_parts[1], "-", week_parts[3], "-", func.coalesce(week_parts[4], "1"))
    week_date = case(
        (week_parts[1] != "0000", func.to_date(week_text, "IYYY-IW-ID")),
    )
    day = case(
        (func.pg_input_is_valid(calendar, "date"), cast(calendar, Date)),
        (
            week_date.between(date.min, date.max) & (func.to_char(week_date, "IYYY-IW-ID") == week_text),
            week_date,
        ),
    )
    tail = func.coalesce(date_parts[2], week_parts[5])
    clock = r"[0-9]{2}(?::[0-9]{2}(?::[0-9]{2})?|[0-9]{2}(?:[0-9]{2})?)?"
    clock_parts = cast(func.regexp_match(
        func.substr(tail, 2),
        rf"^({clock})(?:[.,]([0-9]+))?(?:Z|([+-])({clock})(?:[.,]([0-9]+))?)?$",
    ), ARRAY(Text))
    fields = select(day.label("day"), tail.label("tail"), clock_parts.label("clock")).offset(0).subquery()
    parts: Any = fields.c.clock
    tail, day = fields.c.tail, fields.c.day
    hour, minute, second = iso_time_parts(parts[1])
    zone_hour, zone_minute, zone_second = iso_time_parts(parts[4])
    zone_whole = zone_hour * 3600 + zone_minute * 60 + zone_second
    zone_offset = case(
        (zone_whole > 0, zone_whole + fractional_seconds(parts[5])),
        else_=0,
    )
    valid_time = (hour < 24) & (minute < 60) & (second < 60) & (zone_offset < 86_400)
    if business:
        time_of_day = hour * 3600 + minute * 60 + second + fractional_seconds(parts[2])
        utc_time = time_of_day + case((parts[3] == "-", zone_offset), else_=-zone_offset)
        local_time = utc_time + 8 * 3600
        utc_day = day + cast(func.floor(utc_time / 86_400), Integer)
        local_day = day + cast(func.floor(local_time / 86_400), Integer)
        day_min, day_max = date.min, date.max
        business_day = case(
            (parts[3].is_(None) & (func.right(tail, 1) != "Z"), day),
            (utc_day.between(day_min, day_max) & local_day.between(day_min, day_max), local_day),
        )
    else:
        business_day = day
    fallback = select(case((tail == "", day), (valid_time, business_day))).scalar_subquery()
    # 大量台账是无时间的 ISO 日期。仅在格式和实际公历日期均有效时直接转换。
    calendar_only = value.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    return case((calendar_only & func.pg_input_is_valid(value, "date"), cast(value, Date)), else_=fallback)


@cache
def unicode_casefold() -> dict[str, str]:
    return {
        character: folded
        for code in range(128, 0x110000)
        if (character := chr(code)) != (folded := character.casefold())
    }


def postgres_casefold(expression: Any):
    # PostgreSQL lower() 不支持多码位折叠。对非 ASCII 字符应用同一 Python Unicode 字表。
    capital = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    ascii_folded = func.translate(expression, capital, capital.lower())
    chars = func.unnest(func.string_to_array(ascii_folded, None)).table_valued(
        "character", with_ordinality="position",
    ).render_derived()
    mapped = literal(unicode_casefold(), type_=JSONB).op("->>")(chars.c.character)
    unicode_folded = select(func.string_agg(
        func.coalesce(mapped, chars.c.character), aggregate_order_by(literal(""), chars.c.position),
    )).scalar_subquery()
    return case(
        (func.octet_length(expression) == func.length(expression), ascii_folded),
        else_=unicode_folded,
    )


def stored_number_contains(number: ColumnElement[str], query: str) -> ColumnElement[bool]:
    encoded = _encode(query)
    # 先经过完整编码单元，避免误匹配原始层转义的尾字符。
    pattern = f"(?i)^(?:[^{_ESCAPE}]|{_ESCAPE}[01])*{escape(encoded)}"
    if encoded != query:
        return number.regexp_match(pattern)
    return case(
        (number.contains(_ESCAPE), number.regexp_match(pattern)),
        else_=number.icontains(query, autoescape=True),
    )


def logical_contract_number(stored: str) -> str:
    return str(_decode(stored))


def contract_rows(
    warehouse: CatalogView, draft: Draft, *,
    exact: str | None = None, number_search: str | None = None,
    batch_id: int | None = None, customer_name: str | None = None,
    signed_from: date | None = None, signed_to: date | None = None,
    settlement_scope: PermissionContext | None = None, settlement_day: date | None = None,
    matching_numbers: Select[Any] | None = None,
) -> Subquery | None:
    if not warehouse.available:
        return None
    pg = warehouse.postgres
    if not pg:
        prepare_sqlite(warehouse)
    enabled = CONTRACT_PATHS.intersection(draft.enabled_paths)
    types = classifications(CONTRACT_PATHS, draft.path_values)
    projections = contract_projections(draft)
    branches = []
    for index, (binding, fields) in enumerate(projections):
        if binding.declared_path is not None:
            paths = enabled.intersection({binding.declared_path})
        else:
            paths = enabled
        if not paths:
            continue
        source = mapped_source(
            warehouse, binding, fields, include_fingerprint=settlement_scope is not None,
        )
        if source is None:
            continue

        if matching_numbers is not None and len(projections) == 1:
            # 区域订单只核对可见订单关联的合同。先缩小号码范围，再解析签约日。
            # 多个绑定必须先按原始行及优先级消歧，不能提前排除其他绑定。
            key = source.c[RawWorkspace.quality_field(binding.fields["contract_no"])]
            source = select(source).where(trim(key, pg, matching=True).in_(matching_numbers)).offset(0).subquery()

        mapped = {name: source.c[RawWorkspace.quality_field(column)]
                  for name, column in binding.fields.items()}

        def field(name: str, columns=mapped):
            return columns[name] if name in columns else cast(null(), Text)

        number = cast(trim(field("contract_no"), pg, matching=True), Text)
        # 结算锁定原有存储号长度口径。台账、合同历史和快搜按逻辑号计数。
        number_for_length = number if settlement_scope is not None else func.replace(number, _ESCAPE, "")
        batch = source.c.ingest_batch_id
        position = source.c[ROW_NUMBER.value]
        query = select(
            number.label("number"), batch.label("batch"), position.label("position"),
            literal(index).label("binding"), literal(binding.source.table_name).label("source_table"),
            field("signed_date").label("signed_raw"),
            cast(trim(field("customer_no"), pg), Text).label("customer_code"),
        ).where(
            number != "", func.length(number_for_length) <= 120,
            number == trim(field("contract_no"), pg),
        )
        if "contract_type" in binding.fields:
            query = query.where(
                trim(field("contract_type"), pg).in_([name for name, path in types.items() if path in paths])
            )
        elif binding.declared_path is None and len(enabled) != 1:
            continue
        if settlement_scope is not None:
            if settlement_scope.data_scope != DataScope.ALL:
                allowed = []
                if settlement_scope.allowed_dept_ids and "department_id" in binding.fields:
                    allowed.append(trim(field("department_id"), pg, matching=True).in_(
                        list(map(str, settlement_scope.allowed_dept_ids)),
                    ))
                if settlement_scope.include_self and "owner_user_id" in binding.fields:
                    allowed.append(
                        trim(field("owner_user_id"), pg, matching=True) == str(settlement_scope.user_id),
                    )
                query = query.where(or_(false(), *allowed))
            if settlement_day is not None and "signed_date" in binding.fields:
                day = signed_day(field("signed_date"), postgres=pg, business=True)
                query = query.where(or_(
                    day.is_(None), day <= (settlement_day if pg else settlement_day.isoformat()),
                ))
            witness = source.c[FINGERPRINT.value]
            query = query.add_columns(
                sql_settlement_key(binding.source.table_name, batch, source.c.raw_doc_no, witness, number, pg)
                .label("settlement_key"),
            )
        if exact is not None:
            query = query.where(number == _encode(exact))
        if number_search is not None:
            query = query.where(stored_number_contains(number, number_search))
        if batch_id is not None:
            query = query.where(batch == batch_id)
        if len(projections) > 1:
            values = [source.c[RawWorkspace.quality_field(name)] for name in fields]
            identity = [batch, source.c.raw_doc_no, *values]
            make_array = func.jsonb_build_array if pg else func.json_array
            query = query.add_columns(
                cast(make_array(source.c.raw_doc_no, *values), Text).label("identity"),
                func.row_number().over(partition_by=identity, order_by=position).label("occurrence"),
            )
        branches.append(query)
    if not branches:
        return None
    rows = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()
    if len(branches) > 1:
        combined = select(
            rows,
            func.row_number().over(
                partition_by=(rows.c.source_table, rows.c.batch, rows.c.identity, rows.c.occurrence),
                order_by=rows.c.binding,
            ).label("preferred"),
        ).subquery()
        rows = select(combined).where(combined.c.preferred == 1).subquery()
    query = select(rows)
    if matching_numbers is not None and len(projections) > 1:
        query = query.where(rows.c.number.in_(matching_numbers))
    if signed_from is not None or signed_to is not None:
        if pg:
            # 批次内大量合同共享业务日。每个原始日期只校验一次，再以等值联接筛选。
            rows = query.cte().prefix_with("MATERIALIZED", dialect="postgresql")
            distinct_dates = select(rows.c.signed_raw).distinct().subquery()
            parsed = select(
                distinct_dates.c.signed_raw, signed_day(distinct_dates.c.signed_raw, postgres=True).label("day"),
            ).cte().prefix_with("MATERIALIZED", dialect="postgresql")
            query = select(rows).join(parsed, parsed.c.signed_raw == rows.c.signed_raw)
            day = parsed.c.day
        else:
            day = signed_day(rows.c.signed_raw, postgres=False)
        if signed_from is not None:
            query = query.where(day >= (signed_from if pg else signed_from.isoformat()))
        if signed_to is not None:
            query = query.where(day <= (signed_to if pg else signed_to.isoformat()))
    if customer_name is not None:
        customers = customer_projection(warehouse, draft, postgres=pg)
        if customers is None:
            return None
        name = customers.c.name
        name = postgres_casefold(name) if pg else func.contract_fold(name)
        query = query.join(customers, customers.c.code == rows.c.customer_code).where(
            name.contains(customer_name, autoescape=True),
        )
    return query.subquery()


def sql_settlement_key(table: str, batch: Any, source_no: Any, witness: Any, number: Any, pg: bool):
    if not pg:
        return func.contract_settlement_key(table, batch, source_no, witness, number)
    # 复用现有持久化标识的 JSON 形状、空格及 ensure_ascii 规则。
    def ascii_json(expression: Any):
        encoded = cast(func.to_json(cast(expression, Text)), Text)
        chars = func.unnest(func.string_to_array(encoded, None)).table_valued(
            "character", with_ordinality="position",
        ).render_derived()
        point = func.ascii(chars.c.character)
        escaped = func.chr(92) + literal("u")
        wide = point - 65536
        character = case(
            (point < 127, chars.c.character),
            (point <= 65535, escaped + func.lpad(func.to_hex(point), 4, "0")),
            else_=escaped + func.to_hex(55296 + wide.op(">>")(10))
            + escaped + func.to_hex(56320 + wide.op("&")(1023)),
        )
        unicode_json = select(func.string_agg(
            character, aggregate_order_by(literal(""), chars.c.position),
        )).scalar_subquery()
        return case(
            ((func.octet_length(encoded) == func.length(encoded)) & (func.strpos(encoded, func.chr(127)) == 0), encoded),
            else_=unicode_json,
        )

    encoded = func.concat(
        "[", ascii_json(literal(table)), ", ", batch, ", ", ascii_json(source_no),
        ", ", func.to_json(cast(witness, Text)), ", ", ascii_json(number), "]",
    )
    return func.encode(func.sha256(func.convert_to(encoded, "UTF8")), "hex")
