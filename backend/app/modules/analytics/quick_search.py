from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    current_web_credential_condition,
    get_permission_context,
    get_web_context,
    get_web_user,
)
from app.core.security import TOKEN_PREFIX
from app.infra.db import Database
from app.modules.analytics.quick_search_contracts import visible_contract_ids
from app.modules.analytics.quick_search_orders import visible_order_numbers
from app.modules.analytics.schemas import READ as OVERVIEW_READ
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_projection_service import (
    contract_projections,
    lock_mapping,
    verify_mapping,
)
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import readable_documents
from app.modules.knowledge.service import NO_STORE
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_service import READ as MAPPING_READ
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.models import DataScope
from app.modules.system.schemas import Id
from app.web_authority import Bearer

RESULTS_PER_KIND = 20
router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["工作台快搜"])


class SearchHit(BaseModel):
    kind: Literal["order", "contract", "document"]
    id: str
    label: str


class SearchResults(BaseModel):
    items: list[SearchHit]


def _web_search_context(request: Request, db: Database, credentials: Bearer) -> PermissionContext:
    # 工作台搜索不认证 MCP 凭据，避免通用鉴权写入协议访问审计。
    if credentials is not None and credentials.credentials.startswith(TOKEN_PREFIX):
        raise HTTPException(403, "此操作需要使用工作台账号登录", headers=NO_STORE)
    return get_web_context(get_permission_context(request, db, credentials))


SearchContext = Annotated[PermissionContext, Depends(_web_search_context)]


def _business_hits(
    request: Request, db: Session, context: PermissionContext, workspace_id: int, query: str,
) -> list[SearchHit]:
    orders = context.allows(OVERVIEW_READ)
    contracts = context.allows(MAPPING_READ) and context.data_scope == DataScope.ALL
    if not (orders or contracts):
        return []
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
    hits = []
    with ruling_warehouse(request, db, workspace_id, source_tables=source_tables) as source:
        if orders:
            warehouse = AnalyticsWarehouse(source, context, version)
            hits.extend(
                SearchHit(kind="order", id=number, label=number)
                for number in visible_order_numbers(db, warehouse, query, RESULTS_PER_KIND)
            )
        if contracts:
            hits.extend(
                SearchHit(kind="contract", id=identifier, label=number)
                for number, identifier in visible_contract_ids(
                    db, context, source, version, draft, query, RESULTS_PER_KIND,
                )
            )
    verify_mapping(db, workspace_id, version.id)
    return hits


@router.get("/quick-search")
def quick_search(
    workspace_id: Id, request: Request, response: Response, db: Database,
    context: SearchContext, credentials: Bearer,
    q: str,
) -> SearchResults:
    response.headers.update(NO_STORE)
    query = q.strip()
    if not query or "\x00" in query:
        raise HTTPException(422, "请输入有效的搜索关键词", headers=NO_STORE)
    hits = _business_hits(request, db, context, workspace_id, query)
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
