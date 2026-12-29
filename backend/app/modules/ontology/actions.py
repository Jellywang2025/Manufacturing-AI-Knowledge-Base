from collections.abc import Callable
from datetime import date, timedelta
from hashlib import sha256

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ontology.catalog import mapping_view
from app.modules.ontology.facade import ontology_queries
from app.modules.ontology.mapping_service import (
    activate_mapping,
    contract_handoff,
    publish_validated_mapping,
)
from app.modules.ontology.mapping_sources import CatalogView
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.ontology.ruling_schemas import (
    CardDetails,
    CardInput,
    Comparison,
    Provenance,
)
from app.modules.ontology.ruling_service import stage_card
from app.modules.ontology.ruling_sources import calculate_delivery, delivery_sources
from app.modules.system.models import User
from app.modules.system.service import audit
from ontology_core.ports import MappingView
from otc_domain_pack.delivery import DEFINITIONS
from otc_domain_pack.mapping_schemas import Draft
from otc_domain_pack.mapping_validation import validate_mapping


def confirm_mapping_proposal(
    draft: Draft, request: Request, db: Session, context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None, *, expected_version: int,
) -> None:
    activate_mapping(draft, request, db, context, credentials, expected_version=expected_version)


def confirm_ruling_proposal(
    form: CardInput, request: Request, db: Session, context: PermissionContext, *,
    authorize: Callable[[], PermissionContext],
) -> CardDetails:
    return stage_card(form, request, db, context, authorize=authorize)


def stage_sandbox_ontology(
    db: Session, context: PermissionContext, draft: Draft, shipment_batch_id: int,
    today: date, owner: User,
) -> tuple[int, int]:
    """在沙箱调用方持有的事务中建立生效映射与首张口径卡。"""
    with ontology_queries(db, context).open_catalog() as warehouse:
        checked = validate_mapping(warehouse, draft)
        if not checked.valid:
            raise HTTPException(422, f"演示数据的对象映射未通过校验。{checked.issues[0].message}")
        version = publish_validated_mapping(
            db, context, draft, checked.yaml, contract_handoff(warehouse, None), None,
        )
        card = _seed_ruling(db, context, warehouse, mapping_view(version), shipment_batch_id, today, owner)
    return version.id, card.id


def _seed_ruling(
    db: Session, context: PermissionContext, warehouse: CatalogView, mapping: MappingView, batch_id: int,
    today: date, owner: User,
) -> RulingCard:
    batch = next(delivery_sources(warehouse, mapping, batch_id), None)
    if batch is None:
        raise HTTPException(422, "演示发货批次缺少口径裁决所需字段")
    totals = calculate_delivery(warehouse, batch)
    provenance = Provenance(**batch.option(mapping.id).model_dump(), raw_doc_nos=totals.raw_doc_nos)
    comparison = [
        Comparison(
            department_name="销售部" if method == "shipped_quantity" else "商务部",
            method=method, definition=definition, value=totals.values[method],
        ).model_dump(mode="json")
        for method, definition in DEFINITIONS.items()
    ]
    card = RulingCard(
        workspace_id=context.selected_workspace(), owner_user_id=owner.id, owner_name=owner.username,
        mapping_version_id=mapping.id, batch_id=batch_id, name="SO-001 交付数量认定",
        request_fingerprint=sha256(f"sandbox:{mapping.id}:{batch_id}".encode()).hexdigest(),
        provenance=provenance.model_dump(mode="json"), comparison=comparison,
    )
    db.add(card)
    db.flush()
    audit(
        db, context.user_id, card.workspace_id, "ontology.ruling.create", card.id,
        after={"status": "PENDING"},
    )
    prior = RulingVersion(
        card_id=card.id, version=1, method="shipped_quantity", definition=DEFINITIONS["shipped_quantity"],
        effective_on=today-timedelta(days=2), confirmed_by=owner.id, confirmed_by_name=owner.username,
    )
    db.add(prior)
    db.flush()
    audit(
        db, owner.id, card.workspace_id, "ontology.ruling.confirm", card.id,
        after={"version": 1, "method": prior.method, "definition": prior.definition},
    )
    return card
