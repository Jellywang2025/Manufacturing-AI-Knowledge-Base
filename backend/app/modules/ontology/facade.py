from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.ontology.access import RULING_CONFIRM, RULING_READ
from app.modules.ontology.catalog import CatalogAdapter, mapping_view
from app.modules.ontology.history_projection import HistoryProjection
from app.modules.ontology.identity import DirectoryAdapter
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_sources import CatalogView
from app.modules.ontology.metric_access import metric_definition_scope
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import AuditLog
from ontology_core.facade import OntologyQueryFacade
from ontology_core.ports import MappingView
from otc_domain_pack.delivery import Method


@dataclass(frozen=True)
class PendingRuling:
    kind: Literal["metric", "ruling"]
    id: int
    title: str
    created_at: datetime


class WorkspaceQueries(OntologyQueryFacade[CatalogView, Method, HistoryProjection]):
    def __init__(self, db: Session, scope: PermissionContext | MappingView) -> None:
        self._db = db
        self._scope = scope if isinstance(scope, PermissionContext) else None
        workspace = scope.selected_workspace() if isinstance(scope, PermissionContext) else scope.workspace_id
        super().__init__(workspace, CatalogAdapter(db, self._scope), DirectoryAdapter(db, RULING_READ, RULING_CONFIRM))

    def mapping_at(self, as_of: datetime) -> MappingView | None:
        """回放沿用当时生效的映射，同一时刻按版本编号取最新。"""
        row = self._db.scalar(
            select(MappingVersion).where(
                MappingVersion.workspace_id == self._workspace_id,
                MappingVersion.created_at <= as_of,
            ).order_by(MappingVersion.created_at.desc(), MappingVersion.id.desc()).limit(1)
        )
        return mapping_view(row) if row else None

    def pending_rulings(self) -> Iterator[PendingRuling]:
        context = self._scope
        if context is None or context.is_fde_admin or not context.allows(RULING_READ) or not context.allows(RULING_CONFIRM):
            return
        workspace = context.selected_workspace()
        can_confirm = current_web_operation_condition(context, RULING_CONFIRM, all_company=True)
        metrics = select(MetricCard.id, MetricCard.name, MetricCard.created_at).join(
            MetricDefinition, MetricDefinition.id == MetricCard.spec_id,
        ).where(
            MetricCard.workspace_id == workspace, MetricCard.active, MetricCard.owner_user_id == context.user_id,
            ~select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).exists(),
            metric_definition_scope(context), can_confirm,
        )
        for identifier, title, created in self._db.execute(metrics):
            yield PendingRuling("metric", identifier, title, created)
        stamp = select(AuditLog.resource_id.label("card_id"), func.min(AuditLog.created_at).label("created")).where(
            AuditLog.action == "ontology.ruling.create", AuditLog.workspace_id == workspace,
        ).group_by(AuditLog.resource_id).subquery()
        legacy = select(RulingCard.id, RulingCard.name, stamp.c.created).join(stamp, stamp.c.card_id == RulingCard.id).where(
            RulingCard.workspace_id == workspace, RulingCard.owner_user_id == context.user_id,
            ~select(RulingVersion.id).where(RulingVersion.card_id == RulingCard.id).exists(),
            current_web_operation_condition(context, RULING_READ, all_company=True), can_confirm,
        )
        for identifier, title, created in self._db.execute(legacy):
            yield PendingRuling("ruling", identifier, title, created)


def ontology_queries(
    db: Session, scope: PermissionContext | MappingView,
) -> WorkspaceQueries:
    """将宿主端口组装到请求工作空间或一条已授权映射的历史读取范围。"""
    return WorkspaceQueries(db, scope)


def current_mapping_id(workspace: int):
    """供原单筛选和提交复核内联使用，映射版本随调用方的 SQL 一起求值。"""
    return select(func.max(MappingVersion.id)).where(
        MappingVersion.workspace_id == workspace,
    ).correlate(None).scalar_subquery()


def batch_mapping(db: Session, workspace: int) -> MappingView | None:
    """批次完成事件沿用入库事务和该批次所属工作空间。"""
    return CatalogAdapter(db).active_mapping(workspace)


@contextmanager
def read_landed_catalog(
    db: Session, scope: PermissionContext, *, source_tables: Collection[str] | None = None,
) -> Iterator[CatalogView]:
    try:
        with ontology_queries(db, scope).open_catalog(source_tables=source_tables) as warehouse:
            yield warehouse
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None
