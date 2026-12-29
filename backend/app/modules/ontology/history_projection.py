from dataclasses import dataclass
from typing import Any, Literal, Protocol

from sqlalchemy import case, literal, select

from app.core.policy import PermissionContext
from app.modules.ontology.access import MAPPING_READ, RULING_READ
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.metric_access import metric_definition_scope
from app.modules.ontology.metric_models import (
    MetricCard,
    MetricDefinition,
    MetricSnapshot,
    MetricVersion,
    snapshot_status,
)
from app.modules.ontology.object_access import OBJECT_READ, object_scope
from app.modules.ontology.object_models import BusinessObject, FormEntry, ObjectVersion
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import AuditLog

type OntologyHistoryCategory = Literal["mappings", "rulings", "supplements"]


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
    context: PermissionContext | None = None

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
            if self.context is not None:
                self._add_metrics(self.context, add)
        if self.context is not None:
            self._add_objects(self.context, include, add)

    def _add_metrics(self, context: PermissionContext, add: AddHistory) -> None:
        workspace = MetricCard.workspace_id == self.workspace_id
        visible = metric_definition_scope(context)
        signed = select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).exists()
        add(
            "rulings", "metric_card", select(MetricCard).join(MetricDefinition).where(workspace, visible),
            MetricCard.id, MetricCard.created_at, MetricCard.name,
            case((~MetricCard.active, "inactive"), (signed, "confirmed"), else_="pending"),
            actor=MetricCard.created_by, permission=RULING_READ, all_company=True,
        )
        add(
            "rulings", "metric_spec", select(MetricDefinition).where(visible),
            MetricDefinition.id, MetricDefinition.created_at, MetricDefinition.definition["label"].as_string(),
            literal("defined"), actor=MetricDefinition.actor_id, permission=RULING_READ, all_company=True,
            extra_text=(MetricDefinition.code,),
        )
        add(
            "rulings", "metric_version", select(MetricVersion).join(MetricCard).join(MetricDefinition).where(workspace, visible),
            MetricVersion.id, MetricVersion.confirmed_at, MetricCard.name, MetricVersion.candidate,
            actor=MetricVersion.confirmed_by, permission=RULING_READ, all_company=True, parent=MetricCard.id,
        )
        add(
            "rulings", "metric_snapshot", select(MetricSnapshot).join(
                MetricCard, MetricCard.id == MetricSnapshot.card_id,
            ).join(MetricDefinition).where(workspace, visible),
            MetricSnapshot.id, MetricSnapshot.created_at, MetricCard.name, snapshot_status(),
            actor=MetricSnapshot.actor_id, permission=RULING_READ, all_company=True, parent=MetricCard.id,
        )

    def _add_objects(self, context: PermissionContext, include: IncludeHistory, add: AddHistory) -> None:
        visible = object_scope(context)
        if include("mappings", OBJECT_READ):
            add(
                "mappings", "object_version", select(ObjectVersion).join(BusinessObject).where(visible),
                ObjectVersion.id, ObjectVersion.created_at, ObjectVersion.definition["name"].as_string(),
                case((ObjectVersion.definition["active"].as_boolean(), "active"), else_="inactive"),
                actor=ObjectVersion.actor_id, permission=OBJECT_READ, all_company=False, parent=BusinessObject.id,
                extra_text=(BusinessObject.code,),
            )
        if include("supplements", OBJECT_READ):
            add(
                "supplements", "form_entry", select(FormEntry).join(
                    BusinessObject, BusinessObject.id == FormEntry.object_id,
                ).where(visible),
                FormEntry.id, FormEntry.created_at, BusinessObject.name, literal("recorded"),
                actor=FormEntry.actor_id, permission=OBJECT_READ, all_company=False, parent=BusinessObject.id,
            )
