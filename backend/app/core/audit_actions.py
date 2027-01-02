from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class AuditRequest:
    request_id: str
    ip: str | None


audit_request: ContextVar[AuditRequest | None] = ContextVar("audit_request", default=None)


@dataclass(frozen=True, slots=True)
class AuditActionRegistry:
    """由应用组装，系统模块依此筛选已登记的业务动作。"""

    enterprise_mcp_calls: tuple[str, ...]
    governance_tools: Mapping[str, str] = field(default_factory=dict)
    module_actions: Mapping[str, str] = field(default_factory=dict)

    def label(self, action: str) -> str:
        if action in _ACTIONS:
            return _ACTIONS[action]
        for prefix, label in (("mcp.fde.", "治理 MCP"), ("mcp.", "企业 MCP")):
            if action.startswith(prefix):
                operation, _, outcome = action.removeprefix(prefix).rpartition(".")
                event = _MCP_OPERATIONS.get(operation, "协议操作")
                if prefix == "mcp.fde." and operation.startswith("call."):
                    event = self.governance_tools.get(operation.removeprefix("call."), event)
                return f"{label} · {event} · {_OUTCOMES.get(outcome, '历史记录')}"
        return self.module_actions.get(action, "历史业务操作")


_ACTIONS = {
    "auth.login": "账号登录",
    "auth.logout": "账号退出",
    "auth.change_password": "自主修改密码",
    "workspace.create": "创建企业工作空间",
    "sandbox.otc.create": "创建实景演示工作空间",
    "department.create": "创建部门",
    "department.update": "编辑部门",
    "department.enable": "启用部门",
    "department.disable": "停用部门",
    "department.delete": "删除部门",
    "role.create": "创建角色",
    "role.update": "编辑角色",
    "role.enable": "启用角色",
    "role.disable": "停用角色",
    "role.delete": "删除角色",
    "user.create": "创建员工账号",
    "user.update": "编辑员工账号",
    "user.enable": "启用员工账号",
    "user.disable": "停用员工账号",
    "user.delete": "删除员工账号",
    "user.reset_password": "管理员重置密码",
    "user.kick": "强制员工下线",
    "model.update": "保存模型设置",
    "model.test.success": "模型连通测试成功",
    "model.test.failure": "模型连通测试失败",
    "knowledge.space.create": "创建资料空间",
    "knowledge.space.update": "编辑资料空间",
    "knowledge.document.upload": "上传资料",
    "knowledge.document.purpose": "核验资料用途",
    "knowledge.document.purpose.denied": "资料用途登记被拒绝",
    "knowledge.document.replace": "上传资料新版本",
    "knowledge.document.status": "变更资料状态",
    "knowledge.document.delete": "删除资料",
    "knowledge.document.acl": "更新资料授权",
    "knowledge.document.transfer": "转存企业资料",
    "knowledge.contract.confirm": "确认合同台账",
    "analytics.overview.settings": "更新经营预警设置",
    "analytics.settlement.supplement": "补录结算",
    "analytics.report.share": "分享分析报告",
    "analytics.report.revoke": "撤回报告分享",
    "analytics.report.delete": "删除分析报告",
    "ontology.mapping.activate": "激活对象映射",
    "ontology.ruling.create": "创建口径裁决卡",
    "ontology.ruling.confirm": "确认口径裁决",
    "ontology.ruling.published": "发布口径计算",
    "ontology.ruling.recalculated": "历史口径重算",
    "ontology.object.configure": "配置业务对象",
    "ontology.form.submit": "提交业务对象补录",
    "ontology.metric.specify": "声明指标口径",
    "ontology.metric.create": "创建指标裁决卡",
    "ontology.metric.edit": "修改指标裁决卡",
    "ontology.metric.confirm": "签字确认指标口径",
    "ontology.metric.snapshot": "生成历史指标结果",
    "otc.commitment.created": "登记交付承诺",
    "otc.commitment.updated": "修改交付承诺",
    "otc.commitment.disabled": "停用交付承诺",
    "otc.commitment.contact_added": "新增交付联系人",
    "otc.commitment.contact_closed": "结束交付联系人任期",
    "otc.commitment.reschedule": "登记客户协商改期",
    "otc.commitment.progress": "更新分段交付进度",
    "otc.bank_receipt.imported": "登记银行流水",
    "otc.bank_receipt.updated": "修改银行流水依据",
    "otc.bank_receipt.disabled": "停用银行流水",
    "otc.bank_claim.created": "确认代付拆单认领",
    "ingestion.datasource.create": "登记数据源",
    "ingestion.datasource.update": "修改数据源",
    "ingestion.datasource.delete": "删除数据源",
    "ingestion.datasource.schedule.update": "更新数据源同步计划",
    "ingestion.batch.completed": "落仓完成",
    "ingestion.batch.failed": "落仓失败",
    "ingestion.batch.interrupted": "落仓中断",
    "ingestion.quality.run": "执行数据体检",
    "ingestion.quality.remediation_export": "导出源头整改建议单",
    "ingestion.gap.create": "登记数据缺口",
    "ingestion.gap.update": "修改数据缺口",
    "ingestion.gap.delete": "删除数据缺口",
    "ingestion.gap.template": "下载补录模板",
    "ingestion.gap.supplement": "人工补录数据缺口",
    "ingestion.gap.supplement_failed": "数据缺口补录失败",
    "ingestion.reconciliation.confirm": "确认补录核对结果",
    "ingestion.reconciliation.export": "导出补录核对清单",
    "fde.item.create": "创建治理核对项",
    "fde.item.update": "编辑治理核对项",
    "fde.item.delete": "删除治理核对项",
    "fde.item.delete_pending": "登记待清理治理核对项",
    "fde.note.create": "创建治理纪要",
    "fde.note.update": "编辑治理纪要",
    "fde.note.delete": "删除治理纪要",
    "fde.attachment.upload": "上传治理附件",
    "fde.attachment.download": "下载治理附件",
    "fde.attachment.delete": "删除治理附件",
    "fde.attachment.delete_pending": "登记待清理治理附件",
    "mcp.issue": "签发企业令牌",
    "mcp.revoke": "撤销企业令牌",
    "mcp.authenticate": "验证企业令牌",
    "mcp.publication.enable": "发布企业 MCP 服务",
    "mcp.publication.disable": "关闭企业 MCP 服务",
    "mcp.fde.token.issue": "签发治理令牌",
    "mcp.fde.token.revoke": "撤销治理令牌",
    "mcp.fde.draft.confirm": "确认治理草案",
    "mcp.fde.draft.reject": "驳回治理草案",
}

_MCP_OPERATIONS = {
    "connect": "建立连接",
    "initialize": "初始化",
    "ping": "检查在线状态",
    "list_tools": "列举工具",
    "message": "协议消息",
    "call.query_orders": "查询订单跟进",
    "call.query_receivables": "查询回款催收",
    "call.query_metrics": "查询经营指标",
    "call.search_documents": "检索企业资料",
    "call.analyze_otc": "执行经营归因分析",
    "call.fde_checklist_update": "修改治理核对项",
    "call.supplement_settlement": "补录结算",
    "call.unknown": "识别未知工具",
}
_OUTCOMES = {
    "started": "开始",
    "partial": "部分成功",
    "allowed": "通过",
    "denied": "拒绝",
    "cancelled": "取消",
    "aborted": "中断",
}
