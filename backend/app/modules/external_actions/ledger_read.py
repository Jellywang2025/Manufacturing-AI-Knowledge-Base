"""台账、详情和历史共用的读取边界。在同一授权快照中直接核对原仓。"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter

from fastapi import HTTPException, Request
from sqlalchemy import and_, false, func, or_, select, true, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.raw_warehouse import _ESCAPE
from app.modules.analytics.sql_guard import organization_filters
from app.modules.external_actions.access import READ, denied
from app.modules.external_actions.ledger_source import (
    MAX_SOURCE_ID,
    matching_fields,
    order_mapping,
    verified_orders,
)
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.orders import organization_match, source_identity
from app.modules.external_actions.state import position_order, run_view
from app.modules.knowledge.contract_list_queries import trim
from app.web_authority import WebAuthority


@dataclass(frozen=True)
class LedgerQuery:
    q: str | None
    status: str | None
    date_from: datetime | None
    date_to: datetime | None
    limit: int
    offset: int
    compensation: bool


def _warehouse(db: Session, context: PermissionContext):
    resolved = order_mapping(db, context)
    if resolved is None:
        return None
    mapping, draft = resolved
    branches = []
    with verified_orders(db, context, draft, mapping.id) as (_, raw, orders):
        for order, verified in orders:
            fields = matching_fields(raw, order, verified)
            branches.append(select(*(column.label(name) for name, column in fields.items())))
    if not branches:
        return None
    return (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()


def _original(db: Session, context: PermissionContext) -> ColumnElement[bool]:
    rows = _warehouse(db, context)
    if rows is None:
        return false()
    postgres = db.get_bind().dialect.name == "postgresql"
    c = rows.c
    scope = organization_filters(context, "department", "owner")
    visible = true() if scope is None else or_(
        false(), *(organization_match(c[item.field], item.values, postgres) for item in scope)
    )
    # 按批次、物理行关联，再核对单号与归属。组织行权仍按原文匹配。
    same_number = trim(c.number, postgres, matching=True) == func.replace(Run.order_no, _ESCAPE, _ESCAPE + "1")
    return (
        select(c.batch)
        .where(
            c.batch == Run.source_batch,
            c.position == Run.source_position,
            c.batch.between(1, MAX_SOURCE_ID),
            c.position.between(1, MAX_SOURCE_ID),
            same_number.is_(true()),
            source_identity(c.department, c.owner, postgres),
            visible,
        )
        .correlate(Run)
        .exists()
    )


@dataclass(frozen=True)
class LedgerScope:
    authority: tuple[ColumnElement[bool], ...]
    original: ColumnElement[bool]

    @property
    def conditions(self) -> tuple[ColumnElement[bool], ...]:
        return (*self.authority, self.original)


def verified_read[T](
    request: Request, db: Session, context: PermissionContext, read: Callable[[LedgerScope], T],
) -> T:
    current = WebAuthority.capture(context).recheck(db)
    if not current.allows(READ):
        raise HTTPException(403, "当前账号缺少操作权限")
    workspace = current.selected_workspace()

    try:
        authority = (Run.workspace_id == workspace, current_web_operation_condition(current, READ))
        return read(LedgerScope(authority, _original(db, current)))
    except HTTPException as error:
        if error.status_code != 503:
            raise
    except (SQLAlchemyError, KeyError, TypeError, ValueError):
        pass
    denied(request, db, current, ledger_unavailable=True)
    raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试")


def read_ledger(request: Request, db: Session, context: PermissionContext, query: LedgerQuery):
    return verified_read(request, db, context, lambda scope: _page(db, query, scope))


def _page(db: Session, query: LedgerQuery, scope: LedgerScope):
    q, status, date_from, date_to = query.q, query.status, query.date_from, query.date_to
    limit, offset, compensation = query.limit, query.offset, query.compensation
    first_page = offset == 0 and db.get_bind().dialect.name == "postgresql"
    original = scope.original
    filters = list(scope.authority)
    if status:
        filters.append(Run.status == status)
    if compensation:
        filters.append(Run.status == "compensation")
    if q:
        filters.append(
            Run.order_no.icontains(q, autoescape=True)
            | Run.contract_no.icontains(q, autoescape=True)
        )
    if date_from is not None:
        filters.append(Run.created_at >= date_from.astimezone(UTC))
    if date_to is not None:
        filters.append(Run.created_at <= date_to.astimezone(UTC))
    order = Run.created_at.desc(), Run.id.desc()
    if first_page:
        # 首页直接聚合，避免窗口计数暂存全部匹配行。取页仍须逐行核权，
        # IS TRUE 保留按台账索引顺序查原单主键的路径，满页即可停止。
        totals = select(func.count().label("total")).select_from(Run).where(*filters, original).cte()
        page = (
            select(Run.id.label("run_id"))
            .where(*filters, original.is_(true()), select(totals.c.total).scalar_subquery() > 0)
            .order_by(*order)
        )
    else:
        # 深翻页复用已核权的窄投影，避免为跳过的每一行重复查原单。
        matched = select(Run.id.label("run_id"), Run.created_at).where(*filters, original).cte()
        totals = select(func.count().label("total")).select_from(matched).subquery()
        page = select(matched.c.run_id).order_by(matched.c.created_at.desc(), matched.c.run_id.desc())

    # 一条语句内先分页再关联步骤。空页保留同一快照的总数，多步也只计一次动作。
    selected = page.limit(limit).offset(offset).subquery()
    statement = (
        select(totals.c.total, Run, Step)
        .select_from(totals)
        .outerjoin(selected, true())
        .outerjoin(Run, Run.id == selected.c.run_id)
        .outerjoin(Step, and_(Step.run_id == Run.id, Step.workspace_id == Run.workspace_id))
        .order_by(*order, *position_order())
    )
    total = 0
    rows: dict[int, Run] = {}
    steps: dict[int, list[Step]] = defaultdict(list)
    start = perf_counter()
    for total, row, step in db.execute(statement):
        if row is not None:
            rows[row.id] = row
            if step is not None:
                steps[row.id].append(step)
    elapsed = (perf_counter() - start) * 1000
    return elapsed, {
        "items": [run_view(row, steps[row.id]) for row in rows.values()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }
