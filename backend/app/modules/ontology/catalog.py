from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ontology.history_projection import HistoryProjection
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_sources import CatalogView, open_warehouse
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from ontology_core.ports import EffectiveRuling, MappingView
from otc_domain_pack.delivery import Method


def active_mapping_record(db: Session, workspace_id: int) -> MappingVersion | None:
    return db.scalar(
        select(MappingVersion).where(MappingVersion.workspace_id == workspace_id)
        .order_by(MappingVersion.id.desc()).limit(1)
    )


def mapping_view(row: MappingVersion) -> MappingView:
    return MappingView(
        row.id, row.workspace_id, row.created_by, row.created_at, row.public_draft,
        row.contract_history,
    )


class CatalogAdapter:
    def __init__(self, db: Session, context: PermissionContext | None = None):
        self._db = db
        self._context = context

    def active_mapping(self, workspace_id: int) -> MappingView | None:
        row = active_mapping_record(self._db, workspace_id)
        return mapping_view(row) if row is not None else None

    def prior_mappings(self, workspace_id: int, before_id: int) -> Sequence[MappingView]:
        rows = self._db.scalars(
            select(MappingVersion).where(
                MappingVersion.workspace_id == workspace_id, MappingVersion.id < before_id,
            ).order_by(MappingVersion.id)
        )
        return [mapping_view(row) for row in rows]

    def effective_ruling(
        self, workspace_id: int, mapping_id: int, as_of: date,
    ) -> EffectiveRuling[Method] | None:
        row = self._db.execute(
            select(RulingVersion.id, RulingVersion.method)
            .join(RulingCard, RulingCard.id == RulingVersion.card_id)
            .where(
                RulingCard.workspace_id == workspace_id, RulingCard.mapping_version_id == mapping_id,
                RulingVersion.effective_on <= as_of,
            ).order_by(RulingVersion.effective_on.desc(), RulingVersion.id.desc()).limit(1)
        ).first()
        return EffectiveRuling(row.id, row.method) if row is not None else None

    def lock_ruling_cards(self, workspace_id: int, mapping_id: int) -> None:
        self._db.scalars(
            select(RulingCard.id).where(
                RulingCard.workspace_id == workspace_id, RulingCard.mapping_version_id == mapping_id,
            ).order_by(RulingCard.id).with_for_update(read=True)
        ).all()

    def history_projection(self, workspace_id: int) -> HistoryProjection:
        return HistoryProjection(workspace_id, self._context)

    @contextmanager
    def open(self, workspace_id: int, source_tables: Collection[str] | None) -> Iterator[CatalogView]:
        with open_warehouse(self._db, workspace_id, source_tables=source_tables) as warehouse:
            yield warehouse
