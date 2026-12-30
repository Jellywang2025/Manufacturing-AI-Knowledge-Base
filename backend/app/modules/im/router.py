from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import Select, String, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.core.pagination import Filters, ListPage, counted_page
from app.decision_ports import Provider
from app.infra.db import Database
from app.modules.im.models import ImCard, ImConfig, ImDepartment, ImEmployee, ImHistory
from app.modules.im.organization import (
    ActivationInput,
    Admin,
    ProviderInput,
    change_binding,
    config_view,
    disable_config,
    employee_view,
    save_config,
    sync_directory,
)
from app.modules.system.schemas import Id

router = APIRouter(prefix="/im", tags=["办公平台组织"])


@router.get("/providers")
def configs(admin: Admin, db: Database) -> list[dict[str, Any]]:
    return [
        config_view(row)
        for row in db.scalars(
            select(ImConfig)
            .where(
                ImConfig.workspace_id == admin.selected_workspace(),
            )
            .order_by(ImConfig.provider)
        )
    ]


@router.put("/providers/{kind}")
def configure(
    kind: Provider, form: ProviderInput, request: Request, admin: Admin, db: Database
) -> dict[str, Any]:
    return save_config(db, admin, request, kind, form)


@router.post("/providers/{kind}/disable", status_code=204)
def disable(kind: Provider, admin: Admin, db: Database) -> None:
    disable_config(db, admin, kind)


@router.post("/providers/{kind}/sync")
def sync(kind: Provider, request: Request, admin: Admin, db: Database) -> dict[str, int]:
    return {"sync_id": sync_directory(db, admin, request, kind)}


def _page[Model](
    db: Session,
    response: Response,
    query: Select[tuple[Model]],
    page: ListPage,
    *order: Any,
) -> tuple[list[Model], dict[str, int]]:
    size = page.limit or 20
    rows = page.scalars(db, query, response, *order, default_limit=size)
    return rows, {
        "total": int(response.headers["X-Total-Count"]),
        "limit": size,
        "offset": page.offset,
    }


@router.get("/employees")
def employees(
    admin: Admin,
    db: Database,
    response: Response,
    filters: Filters,
    page: ListPage,
    provider: Provider | None = None,
    department: str | None = None,
) -> dict[str, Any]:
    query = (
        select(ImEmployee)
        .join(ImConfig, ImConfig.id == ImEmployee.config_id)
        .where(
            ImConfig.workspace_id == admin.selected_workspace(),
            ImConfig.directory_revision == ImEmployee.directory_revision,
        )
    )
    if provider is not None:
        query = query.where(ImConfig.provider == provider)
    if department is not None:
        engine = db.get_bind()
        if engine.dialect.name == "postgresql":
            query = query.where(cast(ImEmployee.department_ids, JSONB).contains([department]))
        else:
            # SQLite 的现有 JSON 列为文本，json_each 直接读取数组文本。
            members = func.json_each(ImEmployee.department_ids).table_valued("value")
            query = query.where(
                select(members.c.value).where(cast(members.c.value, String) == department).exists()
            )
    query = filters.apply(
        query,
        at=ImEmployee.updated_at,
        status=ImEmployee.status,
        text=(ImEmployee.name, ImEmployee.external_id),
    )
    result, metadata = _page(db, response, query, page, ImEmployee.id)
    return {"items": [employee_view(row) for row in result], **metadata}


@router.get("/departments")
def departments(
    provider: Provider,
    admin: Admin,
    db: Database,
    response: Response,
    page: ListPage,
) -> dict[str, Any]:
    query = (
        select(ImDepartment)
        .join(ImConfig, ImConfig.id == ImDepartment.config_id)
        .where(
            ImConfig.workspace_id == admin.selected_workspace(),
            ImConfig.provider == provider,
            ImDepartment.directory_revision == ImConfig.directory_revision,
            ImDepartment.available,
        )
    )
    result, metadata = _page(db, response, query, page, ImDepartment.id)
    return {
        "items": [
            {
                "id": row.external_id,
                "parent_id": row.parent_id,
                "name": row.name,
            }
            for row in result
        ],
        **metadata,
    }


@router.post("/employees/{employee_id}/activate")
def activate(employee_id: Id, form: ActivationInput, admin: Admin, db: Database) -> dict[str, Any]:
    return change_binding(db, admin, employee_id, form)


@router.post("/employees/{employee_id}/disable")
def disable_employee(employee_id: Id, admin: Admin, db: Database) -> dict[str, Any]:
    return change_binding(db, admin, employee_id, None)


def history_view(record: ImHistory) -> dict[str, Any]:
    return {
        "id": record.id,
        "kind": record.kind,
        "title": record.title,
        "status": record.status,
        "actor_id": record.actor_id,
        "config_id": record.config_id,
        "created_at": record.created_at,
        "detail": record.detail,
    }


@router.get("/history")
def histories(
    admin: Admin,
    db: Database,
    filters: Filters,
    page: ListPage,
    kind: str | None = None,
) -> dict[str, Any]:
    query = select(ImHistory).where(ImHistory.workspace_id == admin.selected_workspace())
    if kind is not None:
        query = query.where(ImHistory.kind == kind)
    query = filters.apply(
        query,
        at=ImHistory.created_at,
        status=ImHistory.status,
        actor=ImHistory.actor_id,
        text=(ImHistory.title,),
    )
    size = page.limit or 20
    rows, total = counted_page(
        db, query.subquery(), (("created_at", True), ("id", True)), limit=size, offset=page.offset
    )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "limit": size,
        "offset": page.offset,
    }


@router.get("/history/{record_id}")
def history_detail(record_id: Id, admin: Admin, db: Database) -> dict[str, Any]:
    row = db.scalar(
        select(ImHistory).where(
            ImHistory.id == record_id, ImHistory.workspace_id == admin.selected_workspace()
        )
    )
    if row is None:
        raise HTTPException(404, "记录不存在")
    result = history_view(row)
    card_id = row.detail.get("card_id")
    if row.kind == "delivery" and isinstance(card_id, int):
        result["delivery_status"] = db.scalar(
            select(ImCard.status).where(
                ImCard.id == card_id, ImCard.workspace_id == row.workspace_id
            )
        )
    return result
