"""S1 公开路由、历史权限、STOP 来源和跨模块只读端口。"""

from fastapi import FastAPI
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.external_actions.access import APPROVE, BREAKER, READ, RECONCILE, SUBMIT
from app.modules.external_actions.connectors import router as connectors_router
from app.modules.external_actions.models import Connector, Step
from app.modules.external_actions.reconcile import router as reconcile_router
from app.modules.external_actions.runs import router as runs_router
from app.modules.external_actions.schemas import TEMPLATES, FieldType
from app.modules.external_actions.stops import ExternalStops
from app.modules.ingestion.models import Datasource
from app.spec07_ports import ConnectorDefinition, Echo

ROUTERS = (connectors_router, runs_router, reconcile_router)

PERMISSIONS = {
    READ: "查看获授权的外部动作和补偿记录",
    APPROVE: "批准受控外部动作的范围和额度",
    BREAKER: "切换外部动作放权档位与全局熔断",
    SUBMIT: "提交获授权销售订单的外部动作",
    RECONCILE: "按获授权原单核平异常外部动作",
}

AUDIT_ACTIONS = {
    "external.denied": "拦截受控外部动作",
    "external.ledger.unavailable": "台账来源完整性暂无法核实",
    "external.control.updated": "修改外部动作放权与熔断",
    "external.grant.created": "登记外部动作额度授权",
    "external.grant.revoked": "撤销外部动作额度授权",
    "external.connector.created": "新建外部连接器",
    "external.connector.edited": "修改外部连接器",
    "external.connector.verified": "核验外部连接器",
    "external.connector.verification_failed": "停用未通过核验的外部连接器",
    "external.connector.disabled": "停用外部连接器",
    "external.connector.bound": "绑定外部连接器模板字段",
    "external.run.submitted": "登记外部动作",
    "external.run.approved": "批准外部动作",
    "external.run.rejected": "驳回外部动作",
    "external.run.stopped": "拦截未派发外部动作并转人工拍板",
    "external.run.recovered": "按当前事实重算未派发外部动作",
    "external.run.dispatching": "登记外部动作派发",
    "external.run.receipt": "保存外部动作回执",
    "external.run.interrupted": "登记外部派发中断",
    "external.run.rechecking": "登记外部回执核查",
    "external.run.retrying": "按原键登记单步补办",
    "external.run.absence_confirmed": "目标已确认该步骤未产生业务效果",
    "external.run.reconciled": "核平单步外部动作",
    "external.run.still_pending": "保留外部动作待核状态",
}


class ExternalActions:
    def template_fields(
        self, db: Session, context: PermissionContext,
    ) -> dict[str, dict[str, FieldType]]:
        """空白厂也可校验安装包支持的字段，实例绑定仍按本厂配置核对。"""
        if not context.is_fde_admin:
            return {}
        return {kind: dict(template.fields) for kind, template in TEMPLATES.items()}

    def definitions(self, db: Session, context: PermissionContext) -> list[ConnectorDefinition]:
        if not context.is_fde_admin:
            return []
        rows = db.scalars(
            select(Connector)
            .where(
                Connector.workspace_id == context.selected_workspace(),
            )
            .order_by(Connector.code)
        )
        return [
            ConnectorDefinition(
                kind=row.kind, code=row.code, version=row.version, fields=TEMPLATES[row.kind].fields
            )
            for row in rows
            if row.kind in TEMPLATES
        ]

    def bound(
        self, db: Session, workspace_id: int, datasource_id: int, datasource_version: int
    ) -> bool:
        # 对已经核验过双向能力的源保留严格的入站模式，即使已关闭出站。
        configured = (
            select(Connector.id)
            .where(
                Connector.workspace_id == workspace_id,
                Connector.datasource_id == datasource_id,
            )
            .exists()
        )
        dispatched = (
            select(Step.id)
            .where(
                Step.workspace_id == workspace_id,
                Step.datasource_id == datasource_id,
                Step.action == "bitable_write",
            )
            .exists()
        )
        return (
            db.scalar(
                select(Datasource.id).where(
                    Datasource.workspace_id == workspace_id,
                    Datasource.id == datasource_id,
                    Datasource.version == datasource_version,
                    Datasource.deleted_at.is_(None),
                    or_(configured, dispatched),
                )
            )
            is not None
        )

    def echoes(
        self,
        db: Session,
        workspace_id: int,
        datasource_id: int,
        datasource_version: int,
        record_ids: set[str],
    ) -> list[Echo]:
        if not record_ids:
            return []
        # 一个分页批量读取全部对应回执。保留目标回读的 JSON 类型，目标水印单独比较。
        rows = db.scalars(
            select(Step)
            .where(
                Step.workspace_id == workspace_id,
                Step.datasource_id == datasource_id,
                Step.datasource_version == datasource_version,
                Step.receipt_no.in_(record_ids),
                Step.action == "bitable_write",
                Step.status == "succeeded",
                Step.modified_at > 0,
            )
            .order_by(Step.modified_at.desc(), Step.id.desc())
        )
        newest: dict[str, Echo] = {}
        for row in rows:
            if row.receipt_no and row.fingerprint and row.modified_at and row.fields is not None:
                newest.setdefault(
                    row.receipt_no,
                    Echo(row.receipt_no, row.fingerprint, row.modified_at, row.fields),
                )
        return list(newest.values())


def install(app: FastAPI) -> None:
    app.state.external_actions = ExternalActions()
    app.state.stop_sources["external"] = ExternalStops(app)
