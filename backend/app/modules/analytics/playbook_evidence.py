from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.overview_service import business_event_date
from app.modules.analytics.playbook_traces import FulfillmentWarehouse, ReceivablesWarehouse
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.ingestion.quality_values import date_value
from app.modules.knowledge.contract_projection_service import (
    ContractRecord,
    automatic,
    displayed_amount,
    identified_contracts,
    original_contract,
    reviewable,
)
from app.modules.knowledge.models import Access, Document, Scope, Space, UserGrant
from app.modules.knowledge.permissions import formal_document_condition, readable_documents
from app.modules.knowledge.qa_material import formal_source, lock_material
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_extraction import normalized
from app.modules.knowledge.review_models import FormalEvidence, RecognitionJob
from app.modules.knowledge.review_service import formal_evidence_query
from app.modules.knowledge.review_types import SourceAnchor
from app.modules.knowledge.service import member_access, read_eligible_user_ids

type Scene = Literal["fulfillment", "receivables"]


class DocumentEvidence(SourceAnchor):
    kind: Literal["document"] = "document"
    document_id: int
    evidence_id: int
    filename: str
    document_version: str
    contract_no: str
    contract_record_id: str | None = Field(default=None, exclude=True)
    label: str
    restricted: bool


def contract_matches(
    db: Session, warehouse: AnalyticsWarehouse, numbers: set[str]
) -> dict[str, list[ContractRecord]]:
    projections = {
        number: identified_contracts(
            db,
            warehouse.warehouse,
            warehouse.mapping,
            warehouse.draft,
            number,
            read_rows=warehouse.identity_rows,
        )
        for number in sorted(numbers)
    }
    customer_ids = {row.customer_code for rows in projections.values() for row, _ in rows}
    customers: dict[str, set[str]] = defaultdict(set)
    for binding in warehouse.bindings("customers"):
        if warehouse.usable(binding, {"customer_no", "customer_name"}):
            code, name = (binding.fields[key] for key in ("customer_no", "customer_name"))
            for customer, label in warehouse.scan(
                binding, (code, name), relation=(code, customer_ids), within_scope=False
            ):
                customers[str(customer or "").strip()].add(normalized(str(label or "")))
    return {
        number: [
            # 沿用合同台账能显示的日期、金额及下游的同号判别规则。
            ContractRecord(
                identity,
                number,
                next(iter(names)) if len(names) == 1 and "" not in names else None,
                row.batch,
                row.source_no,
                row.signed_date if date_value(row.signed_date) is not None else None,
                displayed_amount(row.amount),
            )
            for row, identity in rows
            for names in [customers[row.customer_code]]
        ]
        for number, rows in projections.items()
    }


def current_document_ids(db: Session, context: PermissionContext, ids: set[int]) -> set[int]:
    if not ids:
        return set()
    return set(
        db.scalars(
            readable_documents(context)
            .with_only_columns(Document.id)
            .where(Document.id.in_(ids), formal_document_condition())
        )
    )


def lock_documents(db: Session, workspace: int, ids: set[int]) -> None:
    if not ids:
        return
    by_space: dict[int, set[int]] = defaultdict(set)
    for document_id, space_id in db.execute(
        select(Document.id, Document.space_id)
        .join(Space, Space.id == Document.space_id)
        .where(Space.workspace_id == workspace, Document.id.in_(ids))
    ):
        by_space[space_id].add(document_id)
    for space_id, document_ids in sorted(by_space.items()):
        lock_material(db, workspace, space_id, document_ids)


def share_has_restrictions(
    db: Session, context: PermissionContext, ids: set[int], users: set[int], *, department: bool
) -> bool:
    if not ids:
        return False
    if department:
        # 部门成员未来仍可变化，报告分享不改变资料空间成员和单文件权限。
        return True
    visible = list(
        db.scalars(
            readable_documents(context)
            .where(Document.id.in_(ids), formal_document_condition())
            .execution_options(populate_existing=True)
        )
    )
    if ids != {document.id for document in visible} or any(
        document.scope_type != Scope.COMPANY or not document.allow_download for document in visible
    ):
        return True
    if read_eligible_user_ids(db, context.selected_workspace(), users) != users:
        return True
    for space_id in {document.space_id for document in visible}:
        access = member_access(db, space_id, user_ids=users)
        if any(
            access.get((document.id, user_id)) != Access.READ
            for document in visible
            if document.space_id == space_id
            for user_id in users
        ):
            return True
    return False


def linked_evidence(
    db: Session,
    context: PermissionContext,
    warehouse: AnalyticsWarehouse,
    numbers: set[str],
    scene: Scene,
    allowed_records: set[str] | None,
    business_date: date,
    *,
    document_ids: set[int] | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, str]]:
    if not numbers:
        return [], False, {}
    records = contract_matches(db, warehouse, numbers)
    fulfillment_records: dict[str, str] = {}
    if scene == "fulfillment":
        unique = warehouse.related_keys("contracts", "contract_no", numbers)
        for number in sorted(unique):
            current = [
                (candidate.id, signed)
                for candidate in records.get(number, [])
                if (signed := business_event_date(candidate.signed_date)) is None
                or signed <= business_date
            ]
            if len(current) == 1 and current[0][1] is not None:
                fulfillment_records[number] = current[0][0]
        allowed_records = set(fulfillment_records.values())
    keys = {
        key: record
        for group in records.values()
        for key, record in reviewable(group).items()
        if allowed_records is None or key in allowed_records
    }
    if not keys:
        return [], False, fulfillment_records
    workspace = context.selected_workspace()
    linked: dict[int, ContractRecord] = {}
    by_space: dict[int, set[int]] = defaultdict(set)
    inferred: dict[int, tuple[str, str]] = {}
    candidates = (
        select(Document.id, Document.space_id, ContractLink.record_id, RecognitionJob.pages)
        .join(Space, Space.id == Document.space_id)
        .outerjoin(ContractLink, ContractLink.document_id == Document.id)
        .outerjoin(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(
            Space.workspace_id == workspace,
            formal_document_condition(),
            or_(
                ContractLink.record_id.in_(keys),
                and_(ContractLink.document_id.is_(None), RecognitionJob.status == "READY"),
            ),
        )
    )
    # 初次分析需要识别受限依据。复核只检查原有引用，取得人员锁后不扩大资料锁范围。
    if document_ids is not None:
        candidates = candidates.where(Document.id.in_(document_ids))
    for doc_id, space_id, saved, pages in db.execute(candidates):
        identity = saved
        found = original_contract(pages) if saved is None and pages else None
        if found and (record := automatic(records.get(found[0], []), found[1])):
            identity = record.id
        if identity in keys:
            linked[doc_id] = keys[identity]
            by_space[space_id].add(doc_id)
            if found is not None:
                inferred[doc_id] = found
    for space_id, linked_ids in sorted(by_space.items()):
        lock_material(db, workspace, space_id, linked_ids)

    # 若旧识别结果在等待空间/资料锁时重识，继续使用前先复核归属及有效状态。
    if inferred:
        current = db.execute(
            select(RecognitionJob.document_id, RecognitionJob.pages).where(
                RecognitionJob.document_id.in_(inferred), RecognitionJob.status == "READY"
            )
        )
        stable = {key for key, pages in current if inferred[key] == original_contract(pages)}
        for key in inferred.keys() - stable:
            linked.pop(key)
    formally_active = set(
        db.scalars(
            select(Document.id)
            .join(RecognitionJob, RecognitionJob.document_id == Document.id)
            .where(
                Document.id.in_(linked),
                formal_document_condition(),
                RecognitionJob.status == "READY",
            )
        )
    )

    accessible = {
        item.id: item
        for item in db.scalars(
            readable_documents(context)
            .where(Document.id.in_(formally_active), formal_document_condition())
            .execution_options(populate_existing=True)
        )
    }
    explicit_exclusions = set(
        db.scalars(
            select(UserGrant.document_id).where(
                UserGrant.document_id.in_(accessible), UserGrant.access != Access.READ
            )
        )
    )
    query = formal_evidence_query(context).where(FormalEvidence.document_id.in_(accessible))
    if scene == "fulfillment":
        query = query.where(FormalEvidence.field == "delivery_date")
    else:
        query = query.where(
            or_(
                FormalEvidence.field.in_(("contract_total", "advance_payment", "advance_rate")),
                FormalEvidence.field.startswith("payment_"),
            )
        )
    result = []
    for row in db.scalars(query.order_by(FormalEvidence.document_id, FormalEvidence.id)):
        if formal_source(row) is None:
            continue
        document = accessible[row.document_id]
        result.append(
            {
                **row.data["evidence"][0],
                "document_id": document.id,
                "evidence_id": row.id,
                "filename": document.filename,
                "document_version": document.version,
                "contract_no": linked[document.id].contract_no,
                "contract_record_id": linked[document.id].id,
                "label": row.data["label"],
                "restricted": document.scope_type != Scope.COMPANY
                or not document.allow_download
                or document.id in explicit_exclusions,
            }
        )
    return result, bool(formally_active - accessible.keys()), fulfillment_records


def require_current_contract_evidence(
    db: Session,
    facts: AnalyticsWarehouse,
    business_day: date,
    scene: Scene,
    expected: Sequence[DocumentEvidence],
) -> None:
    if not expected:
        return
    document_ids = {item.document_id for item in expected}
    lock_documents(db, facts.context.selected_workspace(), document_ids)
    warehouse_type = ReceivablesWarehouse if scene == "receivables" else FulfillmentWarehouse
    warehouse = warehouse_type(facts.warehouse, facts.context, facts.mapping, business_day)
    allowed_records = None
    if isinstance(warehouse, ReceivablesWarehouse):
        allowed_records = {row.id for row in warehouse.contracts(db) if row.signed_on is not None}
    current, _, fulfillment_records = linked_evidence(
        db, facts.context, warehouse, {item.contract_no for item in expected}, scene,
        allowed_records, business_day, document_ids=document_ids,
    )
    confirmed = {row["evidence_id"]: DocumentEvidence.model_validate(row) for row in current}
    for item in expected:
        match = confirmed.get(item.evidence_id)
        if match is None or match.model_dump(mode="json") != item.model_dump(mode="json"):
            raise HTTPException(409, "关联资料或原文定位已变化，请重新分析")
        original_record = item.contract_record_id
        if match.contract_record_id != original_record or (
            scene == "fulfillment" and fulfillment_records.get(item.contract_no) != original_record
        ):
            raise HTTPException(409, "关联资料的合同归属已变化，请重新分析")


@dataclass(frozen=True)
class ModelContractBasis:
    """正文实际采用的正式依据及供服务端重新核验的来源。"""

    evidence_index: int
    contract_no: str
    contract_record_id: str | None
    document_id: int
    document_version: str
    evidence_id: int
    page_no: int
    bbox: tuple[float, float, float, float]
    excerpt: str

    def model_fields(self) -> dict[str, str | int]:
        return {
            "依据序号": self.evidence_index,
            "合同号": self.contract_no,
            "原文页": self.page_no,
            "核准依据": self.excerpt,
        }


def guidance_material(
    db: Session, context: PermissionContext, evidence: Mapping[int, DocumentEvidence]
) -> tuple[ModelContractBasis, ...]:
    by_id = {item.evidence_id: (index, item) for index, item in evidence.items()}
    rows = db.scalars(
        formal_evidence_query(context)
        .join(RecognitionJob, RecognitionJob.document_id == FormalEvidence.document_id)
        .where(FormalEvidence.id.in_(by_id), RecognitionJob.status == "READY")
        .order_by(FormalEvidence.id)
        .limit(60)
    )
    return tuple(
        ModelContractBasis(
            evidence_index=index,
            contract_no=item.contract_no,
            contract_record_id=item.contract_record_id,
            document_id=item.document_id,
            document_version=item.document_version,
            evidence_id=row.id,
            page_no=source.page_no,
            bbox=source.bbox,
            excerpt=source.excerpt,
        )
        for row in rows
        if (source := formal_source(row)) is not None
        for index, item in [by_id[row.id]]
    )
