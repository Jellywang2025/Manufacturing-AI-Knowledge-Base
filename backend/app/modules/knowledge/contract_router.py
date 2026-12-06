import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import pairwise
from json import dumps
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.db import Database
from app.modules.ingestion.quality_values import date_value, text_value
from app.modules.knowledge import service
from app.modules.knowledge.models import Document, Status
from app.modules.knowledge.permissions import (
    MANAGE,
    READ,
    current_operation_condition,
    formal_document_condition,
    readable_documents,
)
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_extraction import normalized, page_lines, quality_issue
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.router import no_store
from app.modules.ontology.mapping_allocations import classifications
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_schemas import Binding, Draft
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.mapping_validation import CONTRACT_PATHS
from app.modules.ontology.router_mapping import READ as MAPPING_READ
from app.modules.ontology.router_mapping import Read as MappingRead
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.models import AuditLog, DataScope, Role, UserRole, Workspace
from app.modules.system.schemas import Id, Input
from app.modules.system.service import audit

router = APIRouter(prefix="/knowledge", tags=["合同原件"], dependencies=[Depends(no_store)])
CONTRACT_LABEL = re.compile(r"^本?合同\s*(?:编号|号码|号)\s*:\s*(?P<value>.*)$")
CUSTOMER_LABEL = re.compile(
    r"^(?:甲方(?:\s*\(\s*(?:买方|采购方|采购人)\s*\))?|买方|采购方|采购人|客户名称)"
    r"\s*:\s*(?P<value>.*)$"
)
CLEAR_NUMBER = re.compile(r"[^\W_][\w./\-]{0,119}")
PLACEHOLDER_NUMBERS = {"无", "空", "未知", "待定", "待核", "暂无", "同上", "不明", "未填"}
RECORD_ID = re.compile(r"(?P<key>[A-Za-z0-9_-]{1,640})\.[0-9a-f]{64}")


class LinkInput(Input):
    record_id: Annotated[str, StringConstraints(min_length=1, max_length=720)]


@dataclass(frozen=True)
class ContractRecord:
    id: str
    contract_no: str
    customer_name: str | None
    source_batch_id: int
    source_record_no: str
    signed_date: str | None
    contract_amount: str | None

    def review_key(self) -> tuple[str | None, int, str, str | None, str | None]:
        return (
            self.customer_name,
            self.source_batch_id,
            self.source_record_no,
            self.signed_date.strip() if self.signed_date is not None else None,
            self.contract_amount.strip() if self.contract_amount is not None else None,
        )


@dataclass(frozen=True)
class ProjectedContract:
    digest: str
    key: tuple[object, ...]
    table: str
    batch: int
    source_no: str
    row_witness: int | str
    columns: tuple[str, ...]
    customer_code: str
    signed_date: str | None
    amount: str | None


def require_contract_access(
    db: Session, context: PermissionContext, *, document_permission: str | None = None
) -> None:
    conditions = [current_operation_condition(context, MAPPING_READ)]
    if not context.is_fde_admin:
        # 原始台账没有可靠部门归属，沿用映射模块的全公司数据权限边界。
        all_company = (
            select(Role.id)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(
                UserRole.user_id == context.user_id,
                Role.workspace_id == context.workspace_id,
                Role.data_scope == DataScope.ALL,
            )
            .exists()
        )
        conditions.append(all_company)
    if document_permission:
        conditions.append(current_operation_condition(context, document_permission))
    if db.scalar(select(1).where(*conditions)) is None:
        raise HTTPException(403, "当前账号缺少合同台账或资料操作权限", headers=service.NO_STORE)


def main_bindings(draft: Draft, object_name: str, fields: set[str]) -> list[Binding]:
    return [
        binding
        for binding in draft.bindings
        if binding.kind == "main"
        and binding.object == object_name
        and fields <= binding.fields.keys()
    ]


def customers(warehouse: Warehouse, draft: Draft, codes: set[str]) -> dict[str, str]:
    names: dict[str, set[str]] = defaultdict(set)
    for binding in main_bindings(draft, "customers", {"customer_no", "customer_name"}):
        code, name = (binding.fields[key] for key in ("customer_no", "customer_name"))
        for _, _, customer_no, customer_name in warehouse.matching_rows(
            binding.source, (code, name), code, sorted(codes)
        ):
            key = str(customer_no or "").strip()
            value = normalized(str(customer_name or ""))
            names[key].add(value)
    return {
        code: next(iter(choices))
        for code, choices in names.items()
        if len(choices) == 1 and "" not in choices
    }


def displayed_amount(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        number = Decimal(value.strip())
    except InvalidOperation:
        return None
    # 台账只显示原值，金额汇总的数值尺度限制不适用。
    return value if number.is_finite() else None


def contract_projections(draft: Draft) -> list[tuple[Binding, tuple[str, ...]]]:
    return [
        (binding, tuple(dict.fromkeys(binding.fields[field] for field in sorted(binding.fields))))
        for binding in main_bindings(draft, "contracts", {"contract_no", "customer_no"})
    ]


def raw_text(values: list[object], index: int | None) -> str | None:
    value = values[index] if index is not None else None
    return str(value) if value is not None else None


type ContractRowReader = Callable[
    [Binding, tuple[str, ...], str, str, set[int] | None], Iterable[tuple[object, ...]]
]


def projected_contracts(
    warehouse: Warehouse,
    draft: Draft,
    number: str,
    *,
    visible_batches: set[int] | None = None,
    read_rows: ContractRowReader | None = None,
) -> list[ProjectedContract]:
    records: list[ProjectedContract] = []
    counts: dict[tuple[object, ...], int] = defaultdict(int)
    enabled = CONTRACT_PATHS.intersection(draft.enabled_paths)
    contract_types = classifications(CONTRACT_PATHS, draft.path_values)
    for binding, fields in contract_projections(draft):
        number_column = binding.fields["contract_no"]
        customer_index = fields.index(binding.fields["customer_no"])
        type_column = binding.fields.get("contract_type")
        type_index = fields.index(type_column) if type_column else None
        date_column = binding.fields.get("signed_date")
        amount_column = binding.fields.get("contract_amount")
        date_index = fields.index(date_column) if date_column else None
        amount_index = fields.index(amount_column) if amount_column else None
        default = binding.declared_path or (next(iter(enabled)) if len(enabled) == 1 else None)
        # 排除同一物理行被多份绑定重复计算，保留同批相同业务键的独立记录。
        seen_in_binding: dict[tuple[object, ...], int] = defaultdict(int)
        rows = (
            read_rows(binding, fields, number_column, number, visible_batches)
            if read_rows is not None
            else warehouse.matching_rows(
                binding.source,
                fields,
                number_column,
                [number],
                include_row_witness=True,
                visible_batches=visible_batches,
            )
        )
        for batch, source_no, row_witness, *values in rows:
            assert isinstance(batch, int) and isinstance(source_no, str)
            assert isinstance(row_witness, (int, str))
            path = (
                contract_types.get(text_value(values[type_index]))
                if type_index is not None
                else default
            )
            if path not in enabled or (binding.declared_path and path != binding.declared_path):
                continue
            key = (binding.source.table_name, batch, source_no, *values)
            seen_in_binding[key] += 1
            occurrence = seen_in_binding[key]
            if counts[key] >= occurrence:
                continue
            counts[key] = occurrence
            digest = sha256(dumps([warehouse.workspace_id, key, occurrence]).encode()).hexdigest()
            code = str(values[customer_index] or "").strip()
            records.append(
                ProjectedContract(
                    digest=digest,
                    key=key,
                    table=binding.source.table_name,
                    batch=batch,
                    source_no=source_no,
                    row_witness=row_witness,
                    columns=fields,
                    customer_code=code,
                    signed_date=raw_text(values, date_index),
                    amount=raw_text(values, amount_index),
                )
            )
    return records


MAPPING_ACTIVATED = "ontology.mapping.activate"
BATCH_COMPLETED = "ingestion.batch.completed"


def legacy_audit_order(
    db: Session, workspace: int, batch_ids: set[int], publishers: set[int]
) -> dict[tuple[str, int], int]:
    if not publishers:
        return {}
    return {
        (action, resource_id): audit_id
        for action, resource_id, audit_id in db.execute(
            select(AuditLog.action, AuditLog.resource_id, AuditLog.id)
            .where(
                AuditLog.workspace_id == workspace,
                AuditLog.action.in_((MAPPING_ACTIVATED, BATCH_COMPLETED)),
                AuditLog.resource_id.in_(batch_ids | publishers),
            )
            .order_by(AuditLog.id.desc())
        )
        if resource_id is not None
    }


def historical_batches(
    prior: MappingVersion,
    successor: MappingVersion,
    batches: set[int],
    audit_order: dict[tuple[str, int], int],
) -> set[int]:
    handoff = successor.contract_history
    if handoff is not None and handoff.previous_version_id == prior.id:
        return batches.intersection(handoff.completed_batch_ids)
    publication = audit_order.get((MAPPING_ACTIVATED, successor.id))
    if publication is None:
        return batches
    # 旧发布持有企业行锁至提交。排在发布之后的批次完成审计，其外键检查
    # 必须等发布提交，故该批次无法由旧版本读到。缺少此证据时保留可能性。
    return {
        batch for batch in batches if audit_order.get((BATCH_COMPLETED, batch), 0) < publication
    }


def conflicting_digests(
    db: Session,
    warehouse: Warehouse,
    version: MappingVersion,
    number: str,
    current: list[ProjectedContract],
    read_rows: ContractRowReader | None = None,
) -> set[str]:
    by_digest = {row.digest: row for row in current}
    layouts = {(row.table, len(row.columns)) for row in current}
    batches = {row.batch for row in current}
    timeline = list(
        db.scalars(
            select(MappingVersion)
            .where(
                MappingVersion.workspace_id == warehouse.workspace_id,
                MappingVersion.id < version.id,
            )
            .order_by(MappingVersion.id)
        )
    )
    timeline.append(version)
    audit_order = legacy_audit_order(
        db,
        warehouse.workspace_id,
        batches,
        {successor.id for successor in timeline[1:] if successor.contract_history is None},
    )
    bare_owners: dict[str, int | str | None] = {}
    for prior, successor in pairwise(timeline):
        draft = Draft.model_validate(prior.public_draft)
        # 原始键含来源表及投影宽度，其他布局不会产生当前标识。
        if not any(
            (binding.source.table_name, len(fields)) in layouts
            for binding, fields in contract_projections(draft)
        ):
            continue
        visible = historical_batches(prior, successor, batches, audit_order)
        if not visible:
            continue
        previous = projected_contracts(
            warehouse, draft, number, visible_batches=visible, read_rows=read_rows
        )
        repetitions = Counter(row.key for row in previous)
        uses_qualified_ids = prior.contract_history is not None
        for row in previous:
            if row.digest not in by_digest:
                continue
            reuses_another_row = (
                row.digest in bare_owners and bare_owners[row.digest] != row.row_witness
            )
            if uses_qualified_ids and reuses_another_row:
                # 该版本实际可发出的是绑定列投影的新标识，不把未发出的旧式标识累入。
                continue
            bare_owners[row.digest] = (
                None if reuses_another_row or repetitions[row.key] > 1 else row.row_witness
            )
    return {
        digest for digest, owner in bare_owners.items() if owner != by_digest[digest].row_witness
    }


def contract_records(
    db: Session, warehouse: Warehouse, version: MappingVersion, number: str
) -> list[ContractRecord]:
    draft = Draft.model_validate(version.public_draft)
    rows = identified_contracts(db, warehouse, version, draft, number)
    if not rows:
        return []
    customer_names = customers(
        warehouse, draft, {row.customer_code for row, _ in rows if row.customer_code}
    )
    return [
        ContractRecord(
            record_id,
            number,
            customer_names.get(row.customer_code),
            row.batch,
            row.source_no,
            row.signed_date if date_value(row.signed_date) is not None else None,
            displayed_amount(row.amount),
        )
        for row, record_id in rows
    ]


def identified_contracts(
    db: Session,
    warehouse: Warehouse,
    version: MappingVersion,
    draft: Draft,
    number: str,
    *,
    read_rows: ContractRowReader | None = None,
) -> list[tuple[ProjectedContract, str]]:
    rows = projected_contracts(warehouse, draft, number, read_rows=read_rows)
    if not rows:
        return []
    conflicts = conflicting_digests(db, warehouse, version, number, rows, read_rows)
    encoded = urlsafe_b64encode(number.encode()).decode().rstrip("=")
    records = []
    for row in rows:
        digest = row.digest
        if digest in conflicts:
            # 仅冲突记录使用换列后的标识。重复发布同一投影仍解析到同一行。
            digest = sha256(
                dumps(["contract-projection", digest, row.columns]).encode()
            ).hexdigest()
        records.append((row, f"{encoded}.{digest}"))
    return records


def original_contract(pages: Sequence[dict]) -> tuple[str, str] | None:
    numbers: set[str] = set()
    buyers: set[str] = set()
    for page in pages:
        for line in page_lines(RecognitionPage.model_validate(page)):
            number = CONTRACT_LABEL.fullmatch(line.text)
            buyer = CUSTOMER_LABEL.fullmatch(line.text)
            if number:
                value = number["value"].strip()
                if (
                    quality_issue(line.sources)
                    or not CLEAR_NUMBER.fullmatch(value)
                    or value in PLACEHOLDER_NUMBERS
                ):
                    return None
                numbers.add(value)
            if buyer:
                value = buyer["value"].strip()
                if quality_issue(line.sources) or not value or len(value) > 160 or "?" in value:
                    return None
                buyers.add(value)
    if len(numbers) == 1 and len(buyers) == 1:
        return next(iter(numbers)), next(iter(buyers))
    return None


def automatic(candidates: list[ContractRecord], customer: str) -> ContractRecord | None:
    if len(candidates) == 1 and candidates[0].customer_name == customer:
        return candidates[0]
    return None


def reviewable(records: list[ContractRecord]) -> dict[str, ContractRecord]:
    # 同号记录必须能凭台账显示的业务信息区分。
    counts = Counter(item.review_key() for item in records)
    return {item.id: item for item in records if counts[item.review_key()] == 1}


def link_number(record_id: str) -> str | None:
    match = RECORD_ID.fullmatch(record_id)
    if match is None:
        return None
    encoded = match["key"]
    try:
        number = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except (Error, UnicodeError):
        return None
    return number if 1 <= len(number) <= 120 else None


def verify_mapping(db: Session, workspace: int, version_id: int) -> None:
    latest = active_mapping(db, workspace)
    if latest is None or latest.id != version_id:
        raise HTTPException(409, "合同台账的生效映射已变化，请重新查询", headers=service.NO_STORE)


def lock_mapping(db: Session, workspace: int, *, write: bool = False) -> None:
    # 映射发布独占同一行。核对读取与发布串行，提交继续持锁直至写入结束。
    db.scalar(select(Workspace.id).where(Workspace.id == workspace).with_for_update(read=not write))


def link_view(record: ContractRecord | None) -> dict[str, str | None]:
    if record is None:
        return {"status": "NEEDS_REVIEW", "record_id": None}
    return {"status": "LINKED", "record_id": record.id, "contract_no": record.contract_no}


@router.get("/documents/{document_id}/contract-link")
def get_link(
    document_id: Id, request: Request, context: MappingRead, db: Database
) -> dict[str, str | None]:
    require_contract_access(db, context, document_permission=READ)
    document = service.readable_document(db, context, document_id)
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    version = active_mapping(db, workspace)
    record = None
    original = None
    selected = None
    if version is not None and document.version and document.status == Status.ACTIVE:
        selected = db.get(ContractLink, document_id)
        job = db.get(RecognitionJob, document_id)
        with ruling_warehouse(request, db, workspace) as warehouse:
            if selected is not None and (number := link_number(selected.record_id)):
                records = contract_records(db, warehouse, version, number)
                record = reviewable(records).get(selected.record_id)
            elif job and job.status == "READY" and (found := original_contract(job.pages)):
                original = found
                record = automatic(contract_records(db, warehouse, version, found[0]), found[1])
    require_contract_access(db, context, document_permission=READ)
    final = service.readable_document(db, context, document_id)
    if not final.version or final.status != Status.ACTIVE:
        return link_view(None)
    if version is not None:
        verify_mapping(db, workspace, version.id)
    if record is not None:
        latest = db.get(ContractLink, document_id, populate_existing=True)
        if selected is not None:
            if latest is None or latest.record_id != record.id:
                return link_view(None)
        else:
            job = db.get(RecognitionJob, document_id, populate_existing=True)
            if (
                latest
                or not job
                or job.status != "READY"
                or original_contract(job.pages) != original
            ):
                return link_view(None)
    return link_view(record)


@router.put("/documents/{document_id}/contract-link")
def set_link(
    document_id: Id, form: LinkInput, request: Request, context: MappingRead, db: Database
) -> dict[str, str | None]:
    require_contract_access(db, context, document_permission=MANAGE)
    document = service.readable_document(db, context, document_id)
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=True)
    service.space_for(db, context, document.space_id, lock=True, operation=MANAGE)
    document = service.editable_document(db, context, document_id, lock=True)
    version = active_mapping(db, workspace)
    number = link_number(form.record_id)
    selected = None
    if version is not None and number and document.version and document.status == Status.ACTIVE:
        with ruling_warehouse(request, db, workspace) as warehouse:
            records = contract_records(db, warehouse, version, number)
            selected = reviewable(records).get(form.record_id)
    if selected is None:
        raise HTTPException(
            422, "请重新查询本企业生效台账，并选择可核对区分的合同记录", headers=service.NO_STORE
        )
    require_contract_access(db, context, document_permission=MANAGE)
    service.readable_document(db, context, document_id)
    link = db.get(ContractLink, document_id)
    if link is None:
        db.add(ContractLink(document_id=document_id, record_id=form.record_id))
    elif link.record_id == form.record_id:
        return link_view(selected)
    else:
        link.record_id = form.record_id
    audit(db, context.user_id, workspace, "knowledge.contract.confirm", document_id)
    db.commit()
    return link_view(selected)


@router.get("/contracts")
def list_contracts(
    request: Request,
    context: MappingRead,
    db: Database,
    contract_no: Annotated[str, Query(min_length=1, max_length=120)],
) -> list[dict[str, object]]:
    require_contract_access(db, context)
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    version = active_mapping(db, workspace)
    if version is None or not (number := contract_no.strip()):
        return []
    with ruling_warehouse(request, db, workspace) as warehouse:
        records = contract_records(db, warehouse, version, number)
    if not records:
        return []
    eligible = readable_documents(context).where(formal_document_condition()).subquery()
    documents: dict[str, list[tuple[int, str, tuple[str, str] | None]]] = defaultdict(list)
    keys = reviewable(records)
    for document_id, filename, saved, status, pages in db.execute(
        select(
            eligible.c.id,
            eligible.c.filename,
            ContractLink.record_id,
            RecognitionJob.status,
            RecognitionJob.pages,
        )
        .outerjoin(ContractLink, ContractLink.document_id == eligible.c.id)
        .outerjoin(RecognitionJob, RecognitionJob.document_id == eligible.c.id)
        .order_by(eligible.c.id)
    ):
        found = None
        match = saved
        if saved is None and status == "READY" and len(records) == 1:
            found = original_contract(pages)
            if found is not None and found[0] == number:
                record = automatic(records, found[1])
                match = record.id if record is not None else None
        if match is not None and match in keys:
            documents[match].append((document_id, filename, found))
    require_contract_access(db, context)
    verify_mapping(db, workspace, version.id)
    current = {
        document_id: (saved, status, pages)
        for document_id, saved, status, pages in db.execute(
            readable_documents(context)
            .outerjoin(ContractLink, ContractLink.document_id == Document.id)
            .outerjoin(RecognitionJob, RecognitionJob.document_id == Document.id)
            .where(
                formal_document_condition(),
                Document.id.in_({doc_id for group in documents.values() for doc_id, _, _ in group}),
            )
            .with_only_columns(
                Document.id, ContractLink.record_id, RecognitionJob.status, RecognitionJob.pages
            )
        )
    }
    links: dict[str, list[dict[str, object]]] = defaultdict(list)
    for key, entries in documents.items():
        for doc_id, filename, origin in entries:
            if doc_id not in current:
                continue
            saved, status, pages = current[doc_id]
            valid = (
                saved == key
                if origin is None
                else saved is None and status == "READY" and original_contract(pages) == origin
            )
            if valid:
                links[key].append(
                    {
                        "id": doc_id,
                        "filename": filename,
                        "preview_url": f"/api/v1/knowledge/documents/{doc_id}/preview?page=1",
                    }
                )
    return [
        {
            "id": record.id,
            "contract_no": record.contract_no,
            "customer_name": record.customer_name,
            "source_batch_id": record.source_batch_id,
            "source_record_no": record.source_record_no,
            "signed_date": record.signed_date,
            "contract_amount": record.contract_amount,
            "documents": links[record.id],
        }
        for record in records
    ]
