from collections.abc import Collection, Sequence
from dataclasses import dataclass

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from app.core.policy import PermissionContext
from app.modules.system.models import DataScope


@dataclass(frozen=True)
class QueryAccess:
    workspace_id: int
    table: str
    columns: frozenset[str]
    batch_ids: tuple[int, ...]
    department_column: str | None = None
    owner_column: str | None = None
    relation_column: str | None = None
    related_keys: Collection[str] | None = None
    within_scope: bool = True
    identity_witness: tuple[str, ...] | None = None
    fingerprint_columns: tuple[str, ...] = ()


def column(name: str) -> exp.Column:
    return exp.column(name, quoted=True)


def membership(name: str, values: Sequence[str | int], *, trim: bool = False) -> exp.Expr:
    if not values:
        return exp.false()
    field = column(name)
    source = exp.Trim(this=field) if trim else field
    return exp.In(this=source, expressions=[exp.convert(value) for value in values])


def row_fingerprint(fields: tuple[str, ...]) -> exp.Expr:
    values = []
    for name in sorted(fields):
        field = column(name)
        pair = exp.Anonymous(this="list_value", expressions=[exp.convert(name), field.copy()])
        values.append(
            exp.Case(
                ifs=[
                    exp.If(
                        this=exp.Not(this=exp.Is(this=field, expression=exp.Null())),
                        true=exp.Anonymous(this="to_json", expressions=[pair]),
                    )
                ]
            )
        )
    # 后续批次可能扩列。旧行在新列上的空值不改变已有行身份。
    fingerprint = exp.Anonymous(this="concat_ws", expressions=[exp.convert(","), *values])
    return exp.Anonymous(this="sha256", expressions=[fingerprint])


def checked_select(sql: str, access: QueryAccess, context: PermissionContext) -> str:
    """仅接受单表明示投影，批次、业务关系和组织过滤全部由服务端注入。"""
    if context.selected_workspace() != access.workspace_id:
        raise ValueError("查询不属于当前工作空间")
    try:
        statements = parse(sql, read="duckdb")
    except SqlglotError as error:
        raise ValueError("分析查询格式无效") from error
    if len(statements) != 1 or not isinstance(query := statements[0], exp.Select):
        raise ValueError("分析只允许一条只读查询")
    origin = query.args.get("from_")
    table = origin.this if isinstance(origin, exp.From) else None
    if (
        any(
            value is not None and key not in {"expressions", "from_"}
            for key, value in query.args.items()
        )
        or not isinstance(table, exp.Table)
        or not isinstance(table.this, exp.Identifier)
        or {key for key, value in table.args.items() if value is not None} != {"this", "db"}
        or table.name != access.table
        or table.db != "main"
        or not query.expressions
    ):
        raise ValueError("分析表或查询结构未经授权")
    if any(
        not isinstance(item, exp.Column)
        or not isinstance(item.this, exp.Identifier)
        or any(key != "this" and value is not None for key, value in item.args.items())
        or item.name not in access.columns
        for item in query.expressions
    ):
        raise ValueError("分析列未经授权")

    predicates = [membership("ingest_batch_id", access.batch_ids)]
    if access.relation_column is not None and access.related_keys is not None:
        # 关联键取自当前用户已裁剪的主表对象。
        predicates.append(
            membership(access.relation_column, sorted(access.related_keys), trim=True)
        )
    elif not access.within_scope:
        raise ValueError("核对关联时必须限定已授权的对象编号")
    if context.data_scope != DataScope.ALL and access.within_scope:
        departments = (
            membership(
                access.department_column, sorted(map(str, context.allowed_dept_ids)), trim=True
            )
            if access.department_column
            else exp.false()
        )
        owner = (
            membership(access.owner_column, [str(context.user_id)], trim=True)
            if access.owner_column and context.include_self and context.user_id is not None
            else exp.false()
        )
        predicates.append(exp.or_(departments, owner))
    query = query.where(exp.and_(*predicates))
    fields = list(query.expressions)
    if (access.identity_witness is not None or access.fingerprint_columns) and [
        field.name for field in fields[:2]
    ] != ["ingest_batch_id", "raw_doc_no"]:
        raise ValueError("身份查询必须保留批次与原单号")
    if access.identity_witness is not None:
        # 物理列恰好名为 rowid 时，在数据库内构造同一快照的行校验值。
        witness = (
            exp.Anonymous(
                this="sha256",
                expressions=[
                    exp.Anonymous(
                        this="to_json",
                        expressions=[
                            exp.Anonymous(
                                this="list_value",
                                expressions=[column(name) for name in access.identity_witness],
                            )
                        ],
                    )
                ],
            )
            if access.identity_witness
            else column("rowid")
        )
        query.set("expressions", [*fields[:2], witness, *fields[2:]])
        query = query.order_by(*fields)
    if access.fingerprint_columns:
        fields = list(query.expressions)
        query.set(
            "expressions",
            [
                *fields[:2],
                row_fingerprint(access.fingerprint_columns),
                *fields[2:],
            ],
        )
    return query.sql("duckdb")
