from collections.abc import Collection, Iterator
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ontology.access import RULING_CONFIRM, RULING_READ
from app.modules.ontology.catalog import CatalogAdapter
from app.modules.ontology.history_projection import HistoryProjection
from app.modules.ontology.identity import DirectoryAdapter
from app.modules.ontology.mapping_sources import CatalogView
from ontology_core.facade import OntologyQueryFacade
from ontology_core.ports import MappingView
from otc_domain_pack.delivery import Method


def ontology_queries(
    db: Session, scope: PermissionContext | MappingView,
) -> OntologyQueryFacade[CatalogView, Method, HistoryProjection]:
    """将宿主端口组装到请求工作空间或一条已授权映射的历史读取范围。"""
    workspace_id = scope.selected_workspace() if isinstance(scope, PermissionContext) else scope.workspace_id
    return OntologyQueryFacade(
        workspace_id, CatalogAdapter(db, scope if isinstance(scope, PermissionContext) else None),
        DirectoryAdapter(db, RULING_READ, RULING_CONFIRM),
    )


@contextmanager
def read_landed_catalog(
    db: Session, scope: PermissionContext, *, source_tables: Collection[str] | None = None,
) -> Iterator[CatalogView]:
    try:
        with ontology_queries(db, scope).open_catalog(source_tables=source_tables) as warehouse:
            yield warehouse
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None
