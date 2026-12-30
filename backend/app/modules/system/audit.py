"""同事务写入审计，业务调用点显式提供可追溯的关键字段。"""

from collections.abc import Mapping
from uuid import uuid4

from pydantic import JsonValue
from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapper, Session

from app.core.audit_actions import audit_request
from app.modules.system.models import AuditLog, User

# 白名单列出操作对象的结构字段。凭据、原文、请求正文、业务金额及诊断详情不进入台账。
_FIELDS = {
    "workspace": "code name",
    "sandbox.otc.create": "code name",
    "department": "name parent_id ancestors is_active deleted_at disabled_at",
    "role": "code name data_scope permissions custom_dept_ids is_active disabled_at deleted_at",
    "user": "username display_name dept_id role_ids is_active disabled_at deleted_at must_change_password auth_version",
    "auth": "auth_version must_change_password",
    "model": "kind source model_name configured has_api_key endpoint_changed credential_changed",
    "knowledge.space": "name member_ids",
    "knowledge.document": "space_id scope_type allow_download user_grants department_grants",
    "knowledge.contract": "status confirmed_count document_id review_id",
    "analytics.report.share": "user_ids department_ids",
    "analytics.settlement": "status version effective_date record_id",
    "analytics.overview.settings": "warning_days",
    "rule.asset": "status version",
    "harness.decision": "status version",
    "ingestion.batch": "status source_id batch_id row_count interrupted",
    "ingestion.datasource.schedule": "enabled interval_seconds version actor_id",
    "ingestion.datasource": "source_type enabled",
    "ingestion.quality": "source_id batch_id status finding_count",
    "ingestion.gap": "status gap_type owner_user_id record_id deleted row_count changed_fields",
    "ingestion.reconciliation": "status result record_id changed_fields",
    "ontology.mapping": "status active version version_id mapping_version_id previous_version_id activated_version_id",
    "ontology.ruling": "status version version_id previous_version_id effective_date",
    "ontology.object": "version active",
    "ontology.form": "object_id object_version",
    "ontology.metric": "code spec_version name active version version_id effective_on card_id mode candidate",
    "mcp.publication": "enabled published enabled_at disabled_at",
    "mcp.fde.draft": "status kind draft_id decided_by decided_at",
    "mcp.fde.token": "revoked_at expires_at revoked auth_version",
    "mcp.fde.call": "status kind draft_id",
    "mcp.issue": "bound_user_id bound_role_id expires_at",
    "mcp.revoke": "revoked_at",
    "fde.item": "stage_code status completed_by completed_at sort_order deletion_pending changed_fields",
    "fde.note": "item_id created_by created_at updated_at changed_fields",
    "fde.attachment": "item_id size_bytes deletion_pending",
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
    # 仅保留正式驳回动作的说明，不透传来源快照或平台回调正文。
    if action == "harness.decision.reject" and values is not None:
        reason = values.get("reason")
        if isinstance(reason, str) and len(reason) <= 500:
            result["reason"] = reason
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
        row.actor_name = connection.scalar(
            select(func.coalesce(User.display_name, User.username)).where(User.id == row.user_id)
        )
    elif row.mcp_token_id is not None:
        row.actor_name = "企业角色令牌"
