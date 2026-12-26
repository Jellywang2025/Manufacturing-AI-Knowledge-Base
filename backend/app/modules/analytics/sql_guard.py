from collections.abc import Collection, Iterator
from dataclasses import dataclass

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import (
    FINGERPRINT,
    ROW_NUMBER,
    RawColumn,
    RawFilter,
    RawWorkspace,
    workspace_namespace,
)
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
    include_identity: bool = False
    include_fingerprint: bool = False


def column(name: str) -> exp.Column:
    return exp.column(name, quoted=True)


def organization_filters(
    context: PermissionContext, department_column: str | None, owner_column: str | None,
) -> tuple[RawFilter, ...] | None:
    if context.data_scope == DataScope.ALL:
        return None
    allowed: list[RawFilter] = []
    if department_column and context.allowed_dept_ids:
        allowed.append(RawFilter(department_column, frozenset(map(str, context.allowed_dept_ids))))
    if owner_column and context.include_self and context.user_id is not None:
        allowed.append(RawFilter(owner_column, (str(context.user_id),)))
    return tuple(allowed)


@dataclass(frozen=True)
class ReadProjection:
    workspace_id: int
    table: str
    columns: tuple[RawColumn, ...]
    batch_ids: tuple[int, ...]
    relation: RawFilter | None
    organization: tuple[RawFilter, ...] | None

    def rows(self, raw: RawWorkspace) -> Iterator[tuple[object, ...]]:
        if raw.workspace_id != self.workspace_id:
            raise ValueError("查询不属于当前工作空间")
        return raw.rows(
            self.table,
            self.columns,
            self.batch_ids,
            relation=self.relation,
            organization=self.organization,
        )


def checked_select(sql: str, access: QueryAccess, context: PermissionContext) -> ReadProjection:
    """仅接受单表明示投影，批次、业务关系和组织过滤全部由服务端注入。"""
    if context.selected_workspace() != access.workspace_id:
        raise ValueError("查询不属于当前工作空间")
    try:
        statements = parse(sql, read="postgres")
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
        or table.db != workspace_namespace(access.workspace_id)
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

    # 过滤列来自服务端已解析映射，不参与结果投影白名单。
    relation = None
    if access.relation_column is not None and access.related_keys is not None:
        relation = RawFilter(access.relation_column, access.related_keys)
    elif not access.within_scope:
        raise ValueError("核对关联时必须限定已授权的对象编号")

    organization = (
        organization_filters(context, access.department_column, access.owner_column)
        if access.within_scope else None
    )

    fields: tuple[RawColumn, ...] = tuple(item.name for item in query.expressions)
    witnesses = ((ROW_NUMBER,) if access.include_identity else ()) + (
        (FINGERPRINT,) if access.include_fingerprint else ()
    )
    if witnesses:
        if fields[:2] != ("ingest_batch_id", "raw_doc_no"):
            raise ValueError("身份查询必须保留批次与原单号")
        fields = (*fields[:2], *witnesses, *fields[2:])
    return ReadProjection(
        access.workspace_id, access.table, fields, access.batch_ids, relation, organization
    )
