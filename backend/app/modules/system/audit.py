"""同事务写入审计，业务调用点显式提供可追溯的关键字段。"""

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

from pydantic import JsonValue
from sqlalchemy import event, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapper, Session

from app.modules.system.models import AuditLog, User


@dataclass(frozen=True, slots=True)
class AuditRequest:
    request_id: str
    ip: str | None


audit_request: ContextVar[AuditRequest | None] = ContextVar("audit_request", default=None)

# 白名单列出操作对象的结构字段。凭据、原文、请求正文、业务金额及诊断详情不进入台账。
_FIELDS = {
    "workspace": "code name",
    "department": "name parent_id ancestors is_active deleted_at disabled_at",
    "role": "code name data_scope permissions custom_dept_ids",
    "user": "username display_name dept_id role_ids is_active disabled_at deleted_at must_change_password auth_version",
    "auth": "auth_version must_change_password",
    "model": "kind source model_name configured has_api_key",
    "knowledge.space": "name member_ids",
    "knowledge.document": "space_id scope_type allow_download user_grants department_grants",
    "knowledge.contract": "status confirmed_count document_id review_id",
    "analytics.report.share": "user_ids department_ids",
    "analytics.settlement": "status version effective_date record_id",
    "analytics.overview.settings": "warning_days",
    "ingestion.batch": "status source_id batch_id row_count interrupted",
    "ingestion.datasource": "source_type enabled",
    "ingestion.quality": "source_id batch_id status finding_count",
    "ingestion.gap": "status gap_type owner_user_id record_id deleted row_count changed_fields",
    "ingestion.reconciliation": "status result record_id changed_fields",
    "ontology.mapping": "status active version version_id mapping_version_id previous_version_id activated_version_id",
    "ontology.ruling": "status version version_id previous_version_id effective_date",
    "mcp.publication": "enabled published enabled_at disabled_at",
    "mcp.fde.draft": "status kind draft_id decided_by decided_at",
    "mcp.fde.token": "revoked_at expires_at revoked auth_version",
    "mcp.fde.call": "status kind draft_id",
    "mcp.issue": "bound_user_id bound_role_id expires_at",
    "mcp.revoke": "revoked_at",
    "fde": "status assigned_user_id attachment_id items_completed item_count",
}
_GRANT_KEYS = {"user_id", "dept_id", "access", "include_children"}


def _snapshot(action: str, values: Mapping[str, JsonValue] | None) -> dict[str, JsonValue]:
    allowed = next(
        (
            fields
            for prefix, fields in _FIELDS.items()
            if action == prefix or action.startswith(prefix + ".")
        ),
        "",
    )
    result: dict[str, JsonValue] = {}
    for field in allowed.split():
        if values is None or field not in values:
            continue
        value = values[field]
        if field in {"user_grants", "department_grants"} and isinstance(value, list):
            result[field] = [
                {
                    key: item
                    for key, item in entry.items()
                    if key in _GRANT_KEYS and isinstance(item, (int, str, bool))
                }
                for entry in value
                if isinstance(entry, dict)
            ]
        elif not isinstance(value, dict) and (
            not isinstance(value, list) or all(isinstance(item, (int, str)) for item in value)
        ):
            result[field] = value
    return result


def audit(
    db: Session,
    actor_id: int | None,
    workspace_id: int | None,
    action: str,
    resource_id: int | None = None,
    *,
    before: Mapping[str, JsonValue] | None = None,
    after: Mapping[str, JsonValue] | None = None,
    mcp_token_id: int | None = None,
    fde_mcp_token_id: int | None = None,
) -> None:
    previous, current = _snapshot(action, before), _snapshot(action, after)
    db.add(
        AuditLog(
            user_id=actor_id,
            workspace_id=workspace_id,
            action=action,
            resource_id=resource_id,
            mcp_token_id=mcp_token_id,
            fde_mcp_token_id=fde_mcp_token_id,
            diff={"before": previous, "after": current} if previous != current else None,
        )
    )


@event.listens_for(AuditLog, "before_insert")
def stamp_audit(_mapper: Mapper[AuditLog], connection: Connection, row: AuditLog) -> None:
    trace = audit_request.get()
    row.request_id = trace.request_id if trace else uuid4().hex
    row.ip = trace.ip if trace else None
    if row.user_id is not None:
        row.actor_name = connection.scalar(select(User.username).where(User.id == row.user_id))
    elif row.mcp_token_id is not None:
        row.actor_name = "企业角色令牌"
