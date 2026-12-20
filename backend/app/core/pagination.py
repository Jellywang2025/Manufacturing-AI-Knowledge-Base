from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import Depends, HTTPException, Query, Response
from pydantic import AwareDatetime
from sqlalchemy import ColumnElement, Select, false, func, literal, or_, select, true
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.sql.selectable import FromClause


@dataclass(frozen=True)
class HistoryFilters:
    start_at: Annotated[AwareDatetime | None, Query(alias="from")] = None
    end_at: Annotated[AwareDatetime | None, Query(alias="to")] = None
    status: Annotated[str | None, Query(min_length=1, max_length=120)] = None
    q: Annotated[str | None, Query(min_length=1, max_length=120)] = None
    actor_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None

    def __post_init__(self) -> None:
        if self.start_at is not None and self.end_at is not None and self.start_at > self.end_at:
            raise HTTPException(422, "开始时间不得晚于结束时间")

    def apply[Row: tuple[Any, ...]](
        self,
        statement: Select[Row],
        *,
        at: InstrumentedAttribute[datetime] | ColumnElement[datetime],
        status: Any,
        actor: Any = None,
        text: tuple[Any, ...] = (),
    ) -> Select[Row]:
        if self.start_at is not None:
            statement = statement.where(at >= self.start_at.astimezone(UTC))
        if self.end_at is not None:
            statement = statement.where(at <= self.end_at.astimezone(UTC))
        if self.status is not None:
            statement = statement.where(status == self.status)
        if self.actor_id is not None:
            statement = statement.where(actor == self.actor_id)
        if self.q is not None:
            statement = statement.where(
                or_(false(), *(field.icontains(self.q, autoescape=True) for field in text))
            )
        return statement


Filters = Annotated[HistoryFilters, Depends(HistoryFilters)]


@dataclass(frozen=True)
class Page:
    limit: Annotated[int | None, Query(ge=1, le=200)] = None
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0

    def rows[Row: tuple[Any, ...]](
        self, db: Session, statement: Select[Row], response: Response, *order: ColumnElement[Any],
        default_limit: int | None = None,
    ) -> list[Row]:
        filtered = statement.order_by(None)
        # 同一 SQL 快照内分别规划计数与有序取页，计数无需排序或物化页面字段。
        total = select(func.count().label("_history_total")).select_from(filtered.subquery()).cte()
        page_rows = filtered.add_columns(func.row_number().over(order_by=order).label("_history_position"))
        if self.offset:
            # 同一条语句已取精确总数，越界页无需再次排序或扫描。
            page_rows = page_rows.where(select(total.c._history_total).scalar_subquery() > self.offset)
        page = page_rows.order_by(*order).offset(self.offset).limit(self.limit or default_limit).subquery()
        query = (
            select(page, total.c._history_total).select_from(total.outerjoin(page, true()))
            .order_by(page.c._history_position)
        )
        result = db.execute(
            statement.add_columns(page.c._history_position, total.c._history_total)
            .from_statement(query),
        ).all()
        response.headers["X-Total-Count"] = str(result[0][-1])
        return [cast(Row, tuple(row[:-2])) for row in result if row[-2] is not None]

    def scalars[Value](
        self, db: Session, statement: Select[tuple[Value]], response: Response,
        *order: ColumnElement[Any], default_limit: int | None = None,
    ) -> list[Value]:
        return [row[0] for row in self.rows(db, statement, response, *order, default_limit=default_limit)]


ListPage = Annotated[Page, Depends(Page)]


def counted_page(
    db: Session, relation: FromClause, order: tuple[tuple[str, bool], ...], *,
    limit: int, offset: int, reuse_rows: bool = True,
) -> tuple[list[Mapping[Any, Any]], int]:
    # 总数和页面共用已授权的关系及同一次 SQL 快照，空页也保留总数。
    rows = select(relation).cte()
    if not reuse_rows:
        # PostgreSQL 可分别优化计数及有序取页。
        rows = rows.prefix_with("NOT MATERIALIZED", dialect="postgresql")
    count = select(func.count().label("_page_total")).select_from(rows).cte()

    def ordering(source: FromClause):
        return [source.c[name].desc() if descending else source.c[name] for name, descending in order]

    page_rows = select(rows, literal(True).label("_page_has_item"))
    if offset:
        page_rows = page_rows.where(select(count.c._page_total).scalar_subquery() > offset)
    page = page_rows.order_by(*ordering(rows)).limit(limit).offset(offset).subquery()
    result = db.execute(
        select(page, count.c._page_total).select_from(count.outerjoin(page, true()))
        .order_by(*ordering(page))
    ).mappings().all()
    return [row for row in result if row["_page_has_item"]], result[0]["_page_total"]
