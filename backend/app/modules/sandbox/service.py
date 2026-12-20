from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from logging import getLogger
from secrets import token_urlsafe
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field, SecretStr, StringConstraints, field_serializer
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_fresh_web_authority
from app.infra.minio_client import StorageProvider
from app.infra.raw_warehouse import RawWorkspace
from app.modules.analytics.overview_service import business_date
from app.modules.ingestion.loader_raw import normalize_rows
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_check_service import evaluate, record_check
from app.modules.knowledge.models import Document, Space, SpaceMember
from app.modules.mcp_server.models import FdeToken, GovernanceDraft
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_service import contract_handoff, publish_validated_mapping
from app.modules.ontology.mapping_sources import Warehouse, open_warehouse
from app.modules.ontology.mapping_validation import validate_mapping
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.ontology.ruling_schemas import DEFINITIONS, Comparison, Provenance
from app.modules.ontology.ruling_sources import calculate_delivery, delivery_sources
from app.modules.sandbox import otc
from app.modules.sandbox.documents import NAMESPACE, Original, case_originals, stage_documents
from app.modules.system.models import DataScope, Department, User, Workspace, utc_now
from app.modules.system.schemas import Input, RoleInput, UserInput, WorkspaceView
from app.modules.system.service import WorkspaceCreatedHook, audit, create_user, save_role

NAME = "华兴精密机械有限公司"
SOURCE = "华兴演示ERP"
logger = getLogger(__name__)
COMMON = ("analytics:overview:read", "knowledge:read")
LEAD = (
    *COMMON, "analytics:playbook:read", "analytics:report:read",
    "ontology:ruling:read", "ontology:ruling:confirm", "ontology:mapping:read",
)
ROLES = {
    "finance-clerk": (
        "财务专员", "财务", DataScope.DEPT_ONLY,
        (*COMMON, "analytics:settlement:supplement", "knowledge:manage"),
    ),
    "sales-clerk": (
        "销售专员", "销售", DataScope.SELF_ONLY, (*COMMON, "ingestion:gap:read", "ingestion:gap:write", "ingestion:gap:upload"),
    ),
    "commerce-clerk": (
        "商务专员", "商务", DataScope.DEPT_ONLY,
        (*COMMON, "knowledge:upload", "knowledge:manage", "ontology:mapping:read"),
    ),
    "finance-director": (
        "财务总监", "财务", DataScope.ALL, (*LEAD, "analytics:metric:receivables"),
    ),
    "sales-director": ("销售总监", "销售", DataScope.ALL, LEAD),
    "chair": (
        "老板", "管理", DataScope.ALL, (
            *LEAD, "analytics:metric:receivables", "system:audit:read",
            "ingestion:quality:read", "ingestion:gap:read", "mcp:publish",
        ),
    ),
}
type DemoRole = Annotated[str, StringConstraints(pattern=r"^[a-z-]{3,20}$")]


class SandboxInput(Input):
    code: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$")]
    initial_passwords: dict[DemoRole, Annotated[SecretStr, Field(min_length=16, max_length=256)]] = (
        Field(default_factory=dict, repr=False, max_length=6)
    )


class Account(Input):
    user_id: int
    role: str
    username: str
    initial_password: SecretStr | None = Field(default=None, repr=False)

    @field_serializer("initial_password", when_used="json")
    def password_for_operator(self, value: SecretStr | None) -> str | None:
        return value.get_secret_value() if value is not None else None


class Sandbox(Input):
    workspace: WorkspaceView
    business_date: date
    accounts: list[Account]
    batches: dict[str, int]
    quality_check_id: int
    mapping_version_id: int
    ruling_card_id: int
    knowledge_space_id: int
    document_ids: dict[str, int]
    governance_draft_ids: list[int]


def create_workspace(
    db: Session, context: PermissionContext, storage: StorageProvider,
    form: SandboxInput, hooks: Sequence[WorkspaceCreatedHook],
) -> Sandbox:
    if not context.is_fde_admin:
        raise HTTPException(403, "此操作仅向 FDE 超管开放")
    if set(form.initial_passwords) - ROLES.keys():
        raise HTTPException(422, "初始口令含未知演示岗位")
    require_fresh_web_authority(db, context)
    if db.scalar(select(Workspace.id).where(Workspace.code == form.code)) is not None:
        raise HTTPException(409, "工作空间编码已存在")
    if db.get_bind().dialect.name == "postgresql":
        workspace_id = db.scalar(text("SELECT nextval(pg_get_serial_sequence('sys_workspace', 'id'))"))
    else:
        # SQLite 由 Workspace 主键最终仲裁同一 ID 的并发争用。原件键始终随机。
        workspace_id = (db.scalar(select(func.max(Workspace.id))) or 0) + 1
    assert isinstance(workspace_id, int)
    db.rollback()

    today = business_date()
    originals = case_originals(today)
    written = []
    try:
        for original in originals:
            written.append(original.key)
            storage.put(
                NAMESPACE, workspace_id, original.key, original.content,
                content_type=original.media_type,
            )
        return stage_workspace(db, context, storage, form, hooks, workspace_id, today, originals)
    except Exception:
        db.rollback()
        for key in written:
            try:
                referenced = db.scalar(select(Document.id).where(Document.object_key == key))
                db.rollback()
                if referenced is None:
                    storage.delete(NAMESPACE, workspace_id, key)
            except Exception:  # noqa: BLE001 - 保留已提交或当前无法确认的对象。
                db.rollback()
                logger.warning("华兴沙箱原件待清点 workspace=%s object=%s", workspace_id, key)
        raise


def stage_workspace(
    db: Session, context: PermissionContext, storage: StorageProvider, form: SandboxInput,
    hooks: Sequence[WorkspaceCreatedHook], workspace_id: int, today: date, originals: tuple[Original, ...],
) -> Sandbox:
    actor = require_fresh_web_authority(db, context)
    workspace = Workspace(id=workspace_id, code=form.code, name=NAME)
    db.add(workspace)
    db.flush()
    for hook in hooks:
        hook(db, workspace)
    scoped = replace(context, workspace_id=workspace.id)
    departments = {}
    for department_name in dict.fromkeys(item[1] for item in ROLES.values()):
        department = Department(workspace_id=workspace.id, name=f"{department_name}部", ancestors="0")
        db.add(department)
        departments[department_name] = department
    db.flush()
    accounts = [Account(user_id=actor.id, role="FDE", username=actor.username)]
    users = {}
    for code, (role_name, department_name, scope, grants) in ROLES.items():
        role = save_role(db, workspace.id, RoleInput(
            code=code, name=role_name, data_scope=scope, permissions=list(grants),
        ))
        password = form.initial_passwords.get(code) or SecretStr(token_urlsafe(24))
        user = create_user(db, workspace.id, UserInput(
            username=f"{workspace.code}-{code}", password=password, display_name=role_name,
            dept_id=departments[department_name].id, role_ids=[role.id],
        ))
        users[code] = user
        accounts.append(Account(
            user_id=user.id, role=role_name, username=user.username,
            initial_password=None if code in form.initial_passwords else password,
        ))

    data = otc.sheets(
        today, sales_id=users["sales-clerk"].id, sales_dept=departments["销售"].id,
        finance_id=users["finance-clerk"].id, finance_dept=departments["财务"].id,
    )
    raw = RawWorkspace(db.connection(), workspace.id)
    batches = land_case(db, scoped, raw, data)
    findings, evidence = evaluate(db, raw, workspace.id)
    check, _ = record_check(db, scoped, findings, evidence)
    draft = otc.mapping(data)
    with open_warehouse(db, storage, workspace.id) as warehouse:
        checked = validate_mapping(warehouse, draft)
        if not checked.valid:
            raise HTTPException(422, f"演示数据的对象映射未通过校验。{checked.issues[0].message}")
        version = publish_validated_mapping(
            db, scoped, draft, checked.yaml, contract_handoff(warehouse, None), None,
        )
        card = seed_ruling(
            db, scoped, warehouse, version, batches["hx_shipments"], today, users["chair"],
        )

    space = Space(workspace_id=workspace.id, name="华兴合同与经营依据")
    db.add(space)
    db.flush()
    db.add_all(SpaceMember(space_id=space.id, user_id=user.id) for user in users.values())
    document_ids = stage_documents(db, scoped, space, users, originals)
    draft_ids = governance_history(db, scoped, actor)
    audit(
        db, actor.id, workspace.id, "sandbox.otc.create", workspace.id,
        after={"code": workspace.code, "name": workspace.name},
    )
    result = Sandbox(
        workspace=WorkspaceView.model_validate(workspace), business_date=today, accounts=accounts,
        batches=batches, quality_check_id=check.id, mapping_version_id=version.id,
        ruling_card_id=card.id, knowledge_space_id=space.id, document_ids=document_ids, governance_draft_ids=draft_ids,
    )
    require_fresh_web_authority(db, context)
    db.commit()
    return result


def land_case(
    db: Session, context: PermissionContext, raw: RawWorkspace, data: tuple[otc.Sheet, ...],
) -> dict[str, int]:
    batches = {}
    for sheet in data:
        target = f"raw_{sheet.table}"
        columns, rows = normalize_rows([(list(sheet.columns), list(sheet.rows))], sheet.columns[0])
        batch = IngestionBatch(
            workspace_id=context.selected_workspace(), source_system=SOURCE, target_table=target,
            sheet_name=sheet.sheet_name, status="completed", row_count=len(rows),
        )
        db.add(batch)
        db.flush()
        raw.land(target, columns, batch.id, SOURCE, utc_now(), rows)
        audit(
            db, context.user_id, batch.workspace_id, "ingestion.batch.completed", batch.id,
            after={"status": batch.status, "row_count": batch.row_count, "target_table": target},
        )
        batches[sheet.sheet_name] = batch.id
    return batches


def seed_ruling(
    db: Session, context: PermissionContext, warehouse: Warehouse, mapping: MappingVersion, batch_id: int,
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

def governance_history(db: Session, context: PermissionContext, actor: User) -> list[int]:
    now = utc_now()
    workspace_id = context.selected_workspace()
    # 仅为合成历史提供外键。此记录从写入起就已到期且撤回，不签发可使用的令牌。
    retired = FdeToken(
        workspace_id=workspace_id, user_id=actor.id, auth_version=actor.auth_version,
        name="华兴沙箱历史治理回执", token_hash=sha256(token_urlsafe(32).encode()).hexdigest(),
        token_mask="已退役", expires_at=now, revoked_at=now,
    )
    db.add(retired)
    db.flush()
    ids = []
    for elapsed, status, requested in (
        (2, "REJECTED", True), (1, "CONFIRMED", False), (0, "PENDING", True),
    ):
        decided = elapsed > 0
        draft = GovernanceDraft(
            workspace_id=workspace_id, token_id=retired.id, kind="publication",
            arguments={"published": requested}, status=status,
            created_at=now - timedelta(days=elapsed),
            decided_at=now - timedelta(days=elapsed, minutes=-5) if decided else None,
            decided_by=actor.id if decided else None,
        )
        db.add(draft)
        db.flush()
        ids.append(draft.id)
    return ids
