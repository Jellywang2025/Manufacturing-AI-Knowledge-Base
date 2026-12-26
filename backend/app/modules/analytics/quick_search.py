from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    WebContext,
    current_web_credential_condition,
    current_web_operation_condition,
    get_web_user,
)
from app.infra.db import Database
from app.modules.analytics.quick_search_orders import visible_order_numbers
from app.modules.analytics.schemas import READ as OVERVIEW_READ
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_list_queries import contract_rows
from app.modules.knowledge.contract_projection_service import (
    contract_page_candidates,
    contract_projections,
    lock_mapping,
    main_bindings,
    verify_mapping,
)
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import readable_documents
from app.modules.knowledge.service import NO_STORE
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_service import READ as MAPPING_READ
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.models import DataScope
from app.web_authority import Bearer

RESULTS_PER_KIND = 20
router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["工作台快搜"])


class SearchHit(BaseModel):
    kind: Literal["order", "contract", "document"]
    id: str
    label: str


class SearchResults(BaseModel):
    items: list[SearchHit]


def _contracts(
    db: Session, context: PermissionContext, warehouse: Warehouse, version: MappingVersion,
    draft: Draft, query: str,
) -> list[SearchHit]:
    allowed = current_web_operation_condition(context, MAPPING_READ, all_company=True)
    rows = contract_rows(warehouse, draft, number_search=query)
    if rows is None:
        return []
    page = db.execute(
        select(rows.c.number, rows.c.binding, rows.c.batch, rows.c.position)
        .where(allowed).order_by(rows.c.number, rows.c.binding, rows.c.batch, rows.c.position)
        .limit(RESULTS_PER_KIND)
    ).all()
    candidates = contract_page_candidates(db, warehouse, version, draft, {row.number for row in page})
    projections = contract_projections(draft)
    identifiers = {
        (number, raw.table, raw.columns, raw.batch, raw.row_witness): entry.id
        for number, entries in candidates.items() for raw, entry in entries
    }
    hits = []
    for number, binding_index, batch, position in page:
        binding, columns = projections[binding_index]
        key = (number, binding.source.table_name, columns, batch, position)
        if (identifier := identifiers.get(key)) is not None:
            hits.append(SearchHit(kind="contract", id=identifier, label=number))
    return hits if hits and db.scalar(select(1).where(allowed)) is not None else []


def _business_hits(
    request: Request, db: Session, context: PermissionContext, query: str,
) -> list[SearchHit]:
    orders = context.allows(OVERVIEW_READ)
    contracts = context.allows(MAPPING_READ) and context.data_scope == DataScope.ALL
    if not (orders or contracts):
        return []
    workspace_id = context.selected_workspace()
    lock_mapping(db, workspace_id)
    version = active_mapping(db, workspace_id)
    if version is None:
        return []
    draft = Draft.model_validate(version.public_draft)
    source_tables = set()
    if orders:
        source_tables.update(
            binding.source.table_name for binding in draft.bindings
            if binding.object in {"sales_orders", "contracts"} and binding.kind in {"main", "bridge"}
        )
    if contracts:
        source_tables.update(binding.source.table_name for binding, _ in contract_projections(draft))
        source_tables.update(
            binding.source.table_name
            for binding in main_bindings(draft, "customers", {"customer_no", "customer_name"})
        )
    hits = []
    with ruling_warehouse(request, db, workspace_id, source_tables=source_tables) as source:
        if orders:
            warehouse = AnalyticsWarehouse(source, context, version)
            hits.extend(
                SearchHit(kind="order", id=number, label=number)
                for number in visible_order_numbers(db, warehouse, query, RESULTS_PER_KIND)
            )
        if contracts:
            hits.extend(_contracts(db, context, source, version, draft, query))
    verify_mapping(db, workspace_id, version.id)
    return hits


@router.get("/quick-search")
def quick_search(
    request: Request, response: Response, db: Database, context: WebContext, credentials: Bearer,
    q: str,
) -> SearchResults:
    response.headers.update(NO_STORE)
    query = q.strip()
    if not query or "\x00" in query:
        raise HTTPException(422, "请输入有效的搜索关键词", headers=NO_STORE)
    hits = _business_hits(request, db, context, query)
    documents = (
        readable_documents(context).with_only_columns(Document.id, Document.filename)
        .where(
            current_web_credential_condition(context),
            Document.filename.icontains(query, autoescape=True),
        )
        .order_by(Document.filename, Document.id).limit(RESULTS_PER_KIND)
    )
    hits.extend(
        SearchHit(kind="document", id=str(id_), label=filename)
        for id_, filename in db.execute(documents)
    )
    get_web_user(request, db, credentials)
    return SearchResults(items=hits)
