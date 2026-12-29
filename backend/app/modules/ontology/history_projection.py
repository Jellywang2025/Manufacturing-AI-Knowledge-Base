from dataclasses import dataclass
from typing import Any, Literal, Protocol

from sqlalchemy import case, literal, select

from app.modules.ontology.access import MAPPING_READ, RULING_READ
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import AuditLog

type OntologyHistoryCategory = Literal["mappings", "rulings"]


class IncludeHistory(Protocol):
    def __call__(
        self, group: OntologyHistoryCategory, permission: str, *, all_company: bool = False,
    ) -> bool: ...


class AddHistory(Protocol):
    def __call__(
        self, group: OntologyHistoryCategory, row_kind: str, statement: Any, record_id: Any,
        at: Any, title: Any, status: Any, *, actor: Any, permission: str,
        all_company: bool, parent: Any = None, extra_text: tuple[Any, ...] = (),
    ) -> None: ...


def ruling_history_fields(workspace_id: int):
    created_at = (
        select(AuditLog.created_at)
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action == "ontology.ruling.create",
            AuditLog.resource_id == RulingCard.id,
        )
        .order_by(AuditLog.id)
        .limit(1)
        .scalar_subquery()
    )
    confirmed = select(RulingVersion.id).where(RulingVersion.card_id == RulingCard.id).exists()
    return created_at, case((confirmed, "confirmed"), else_="pending")


@dataclass(frozen=True)
class HistoryProjection:
    workspace_id: int

    def add_to(self, include: IncludeHistory, add: AddHistory) -> None:
        workspace_id = self.workspace_id
        if include("mappings", MAPPING_READ, all_company=True):
            add(
                "mappings", "mapping_version",
                select(MappingVersion).where(MappingVersion.workspace_id == workspace_id),
                MappingVersion.id, MappingVersion.created_at, literal("对象映射版本"),
                literal("published"), actor=MappingVersion.created_by, permission=MAPPING_READ,
                all_company=True, extra_text=(MappingVersion.yaml,),
            )
        if include("rulings", RULING_READ, all_company=True):
            issuer_event, card_status = ruling_history_fields(workspace_id)
            add(
                "rulings", "ruling_card",
                select(RulingCard).where(RulingCard.workspace_id == workspace_id, issuer_event.is_not(None)),
                RulingCard.id, issuer_event, RulingCard.name, card_status,
                actor=RulingCard.owner_user_id, permission=RULING_READ, all_company=True,
            )
            add(
                "rulings", "ruling_version",
                select(RulingVersion).join(RulingCard).where(RulingCard.workspace_id == workspace_id),
                RulingVersion.id, RulingVersion.confirmed_at, RulingCard.name, RulingVersion.method,
                actor=RulingVersion.confirmed_by, parent=RulingCard.id, permission=RULING_READ,
                all_company=True,
            )
