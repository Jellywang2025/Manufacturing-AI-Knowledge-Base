from datetime import date
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Response
from sqlalchemy import ColumnElement, Select, false, func, select, tuple_
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.otc.access import receipt_scope
from app.modules.otc.facts import open_facts
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, Commitment
from app.modules.otc.order_scope import order_condition


def commitment_scope(context: PermissionContext, permission: str) -> tuple[ColumnElement[bool], ...]:
    return (
        Commitment.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, permission),
    )


def commitment_visibility(
    db: Session, context: PermissionContext, permission: str, *, identifier: int | None = None,
) -> tuple[ColumnElement[bool], ...]:
    lock_mapping(db, context.selected_workspace())
    scope = commitment_scope(context, permission)
    if identifier is None:
        contracts = db.scalars(select(Commitment.contract_id).where(*scope).distinct()).all()
        if not contracts:
            return (*scope, false())
        with open_facts(db, context, orders=True) as facts:
            return (*scope, order_condition(facts, contracts) if facts else false())
    scope = (*scope, Commitment.id == identifier)
    order_key = (
        Commitment.contract_id, Commitment.sales_order_no,
        Commitment.order_batch_id, Commitment.order_source_position,
    )
    linked = db.execute(select(*order_key).where(*scope).distinct()).tuples().all()
    with open_facts(db, context, orders=True) as facts:
        visible = [
            (contract_id, order, batch, position)
            for contract_id, order, batch, position in linked
            if facts is not None and facts.delivery(contract_id, order, original=(batch, position)) is not None
        ]
    return (*scope, tuple_(*order_key).in_(visible))


def receipt_visibility(
    db: Session, context: PermissionContext, permission: str, *, receipt_id: int | None = None,
) -> tuple[ColumnElement[bool], ...]:
    lock_mapping(db, context.selected_workspace())
    scope = receipt_scope(context, permission)
    if receipt_id is not None:
        scope = (*scope, BankReceipt.id == receipt_id)
    linked = db.scalars(
        select(Allocation.contract_id)
        .join(BankClaim, BankClaim.id == Allocation.claim_id)
        .join(BankReceipt, BankReceipt.id == BankClaim.receipt_id)
        .where(*scope).distinct()
    ).all()
    visible = []
    if linked:
        with open_facts(db, context) as facts:
            visible = [
                identifier for identifier in linked
                if facts is not None and facts.contract(identifier) is not None
            ]
    # 即使第一次查询尚无认领，也拦住两次读取之间才提交的未核权合同。
    unverified = (
        select(Allocation.id)
        .join(BankClaim, BankClaim.id == Allocation.claim_id)
        .where(BankClaim.receipt_id == BankReceipt.id, Allocation.contract_id.not_in(visible))
        .correlate(BankReceipt)
        .exists()
    )
    return (*scope, ~unverified)


class ListFilters:
    def __init__(
        self, response: Response,
        q: Annotated[str | None, Query(max_length=120)] = None,
        date_from: date | None = None, date_to: date | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 20,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ):
        if date_from is not None and date_to is not None and date_from > date_to:
            raise HTTPException(422, "起始日期不能晚于结束日期")
        self.response = response
        self.q = q.strip() if q else None
        self.date_from = date_from
        self.date_to = date_to
        self.limit = limit
        self.offset = offset

    def criteria(
        self, day: InstrumentedAttribute[date], search: ColumnElement[bool],
    ) -> list[ColumnElement[bool]]:
        result = []
        if self.date_from is not None:
            result.append(day >= self.date_from)
        if self.date_to is not None:
            result.append(day <= self.date_to)
        if self.q:
            result.append(search if "\x00" not in self.q else false())
        return result


Filters = Annotated[ListFilters, Depends()]


def page[Row](db: Session, filters: ListFilters, query: Select[tuple[Row]]) -> list[Row]:
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    filters.response.headers["X-Total-Count"] = str(total or 0)
    return list(db.scalars(query.limit(filters.limit).offset(filters.offset)))
