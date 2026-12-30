"""承诺列表和历史共用的订单原始行授权投影。"""

from collections import defaultdict
from collections.abc import Iterable
from json import dumps

from sqlalchemy import Text, and_, cast, false, func, literal, or_, select, true, tuple_, union_all
from sqlalchemy.dialects.postgresql import JSONB

from app.infra.raw_warehouse import _ESCAPE, ROW_NUMBER, RawWorkspace, _encode
from app.modules.analytics.sql_guard import organization_filters
from app.modules.knowledge.contract_list_queries import trim
from app.modules.otc.facts import Facts
from app.modules.otc.models import Commitment


def visible_orders(facts: Facts, contract_ids: Iterable[str]):
    source = facts.source
    catalog = source.warehouse
    pg = catalog.postgres
    # 合同身份仍由原合同投影判定，保留换列冲突消解、同号歧义和业务行域。
    parents: dict[int, dict[str, str]] = defaultdict(dict)
    for key in contract_ids:
        contract = facts.contract(key)
        if contract is not None:
            for binding in facts.order_bindings(contract):
                parents[id(binding)][key] = _encode(contract.record.contract_no)
    if not parents:
        return None

    orders = []
    grants = []
    for index, binding in enumerate(source.bindings("sales_orders")):
        if not source.usable(binding, {"sales_order_no"}):
            continue
        fields = binding.fields
        scope = organization_filters(source.context, fields.get("department_id"), fields.get("owner_user_id"))
        allowed = parents.get(id(binding))
        columns = {fields["sales_order_no"]}
        if allowed:
            columns.add(fields["contract_no"])
            available = catalog.tables[binding.source.table_name].columns
            columns.update(item.field for item in scope or () if item.field in available)
        raw = catalog.quality_projection(binding.source, tuple(sorted(columns)))
        if raw is None:
            continue
        number = trim(raw.c[RawWorkspace.quality_field(fields["sales_order_no"])], pg, matching=True)
        if pg:
            # 和原单号的精确比较一致，窗口分组不需要语言排序。
            number = number.collate("C")
        reference = cast(literal(None), Text)
        permitted = false()
        if allowed:
            reference = trim(raw.c[RawWorkspace.quality_field(fields["contract_no"])], pg)
            permitted = true() if scope is None else or_(false(), *(
                trim(raw.c[RawWorkspace.quality_field(item.field)], pg, matching=True).in_(sorted(item.values))
                for item in scope if item.field in columns
            ))
            # 表值参数避免把一批父合同展开为成千上万个位置参数。
            payload = dumps(allowed)
            pairs = (func.jsonb_each_text(cast(literal(payload), JSONB)) if pg else func.json_each(payload)).table_valued(
                "key", "value",
            )
            grants.append(select(literal(index).label("binding"), pairs.c.key, pairs.c.value))
        orders.append(select(
            literal(index).label("binding"), number.label("number"), reference.label("reference"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            permitted.label("permitted"),
        ))
    if not grants:
        return None
    # 跨部门和跨绑定重号同样排除，不能先裁剪再判唯一。
    rows = (orders[0] if len(orders) == 1 else union_all(*orders)).subquery()
    unique = select(rows, func.count().over(partition_by=rows.c.number).label("copies")).subquery()
    grant = (grants[0] if len(grants) == 1 else union_all(*grants)).subquery()
    return select(
        grant.c.key.label("contract_id"), unique.c.number, unique.c.batch, unique.c.position,
    ).join_from(unique, grant, and_(
        grant.c.binding == unique.c.binding, grant.c.value == unique.c.reference,
    )).where(unique.c.copies == 1, unique.c.permitted).subquery()


def order_condition(facts: Facts, contract_ids: Iterable[str]):
    rows = visible_orders(facts, contract_ids)
    if rows is None:
        return false()
    match = tuple_(
        Commitment.contract_id, func.replace(Commitment.sales_order_no, _ESCAPE, _ESCAPE + "1"),
        Commitment.order_batch_id, Commitment.order_source_position,
    ).in_(select(rows))
    # 原单与落仓表都还没有统计信息时，避免 PG 对每条承诺重新扫描重号窗口。
    # 成员关系只接受明确匹配，任意原始字段缺失仍拒绝。
    return match.is_(True) if facts.source.warehouse.postgres else match
