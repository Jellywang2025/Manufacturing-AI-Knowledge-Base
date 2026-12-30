import { readOverview } from '../analytics/api';
import { reportRead } from '../analytics/reports/api';
import { canReadMapping } from '../ontology/mapping/types';
import { canReadRulings } from '../ontology/rulings/types';
import { claimRead, deliveryRead } from '../otc/api';
import { rulesRead } from '../rule-assets/api';
import type { Profile } from '../system/types';

export const categories = {
  quality: '数据质量体检',
  batches: '落仓批次',
  mappings: '对象映射',
  rulings: '口径裁决',
  governance_drafts: 'FDE 治理草案',
  supplements: '补录与校准',
  business: '业务台账',
  audit: '合规审计',
};

export type Category = keyof typeof categories;

type Source = {
  category: Category;
  label: string;
  permission: string;
  actor: string;
  authorize?: (profile: Profile) => boolean;
  statuses?: readonly string[];
};

const ruleHistory = { category: 'business', permission: rulesRead } as const;
const ruleStates = ['draft', 'pending', 'active', 'returned', 'declined', 'disabled'];
const exceptionHistory = {
  ...ruleHistory,
  authorize: (profile: Profile) => profile.is_fde_admin || (profile.data_scope === 'ALL'
    && [deliveryRead, 'analytics:metric:receivables'].some((code) => profile.permissions.includes(code))),
};
const imHistory = {
  category: 'business', permission: 'fde', authorize: (profile: Profile) => profile.is_fde_admin,
} as const;
const actionHistory = { category: 'business', permission: 'external:read', actor: '操作人' } as const;
const actionStates = ['replayed', 'shadow', 'stop', 'queued', 'running', 'compensation', 'completed', 'rejected'];

export const sources = {
  quality_check: { category: 'quality', label: '质量体检', permission: 'ingestion:quality:read',
    actor: '体检操作人', statuses: ['completed'] },
  batch: { category: 'batches', label: '落仓批次', permission: 'ingestion:read',
    actor: '批次落仓人', statuses: ['completed', 'processing', 'failed'] },
  mapping_version: { category: 'mappings', label: '映射版本', permission: 'ontology:mapping:read',
    authorize: canReadMapping, actor: '发布人', statuses: ['published'] },
  object_version: { category: 'mappings', label: '业务对象版本', permission: 'ontology:object:read',
    actor: '配置人', statuses: ['active', 'inactive'] },
  form_entry: { category: 'supplements', label: '表单补录', permission: 'ontology:object:read',
    actor: '补录人', statuses: ['recorded'] },
  ruling_card: { category: 'rulings', label: '裁决卡片', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '卡片负责人', statuses: ['pending', 'confirmed'] },
  ruling_version: { category: 'rulings', label: '口径修订', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '确认人', statuses: ['shipped_quantity', 'signed_quantity'] },
  metric_card: { category: 'rulings', label: '指标裁决卡', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '登记人', statuses: ['pending', 'confirmed', 'inactive'] },
  metric_spec: { category: 'rulings', label: '指标声明', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '声明人', statuses: ['defined'] },
  metric_version: { category: 'rulings', label: '指标签字版本', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '签字人', statuses: ['shipped_quantity', 'signed_quantity', 'signed_amount',
      'positive_signed_amount', 'net_amount', 'positive_receipts'] },
  metric_snapshot: { category: 'rulings', label: '历史指标结果', permission: 'ontology:ruling:read',
    authorize: canReadRulings, actor: '登记人', statuses: ['published', 'recalculated'] },
  governance_draft: { category: 'governance_drafts', label: '治理草案', permission: 'fde',
    authorize: (profile) => profile.is_fde_admin, actor: '审批人', statuses: ['PENDING', 'CONFIRMED', 'REJECTED'] },
  data_gap_supplement: { category: 'supplements', label: '数据缺口补录', permission: 'ingestion:gap:read',
    actor: '补录操作人', statuses: ['completed', 'processing', 'failed'] },
  settlement_revision: { category: 'supplements', label: '结算依据补录', permission: readOverview,
    actor: '补录操作人', statuses: ['recorded'] },
  ocr_calibration: { category: 'supplements', label: 'OCR 校准', permission: 'knowledge:read',
    actor: '校准操作人', statuses: ['recorded'] },
  contract: { category: 'business', label: '合同台账', permission: 'ontology:mapping:read',
    authorize: canReadMapping, actor: '来源批次落仓人', statuses: ['registered'] },
  otc_commitment_reschedule: { category: 'business', label: '协商改期', permission: deliveryRead,
    actor: '改期经办人', statuses: ['negotiated'] },
  otc_commitment_event: { category: 'business', label: '交付承诺操作', permission: deliveryRead,
    actor: '承诺经办人', statuses: ['active', 'disabled'] },
  otc_bank_claim: { category: 'business', label: '代付拆单认领', permission: claimRead,
    actor: '认领经办人', statuses: ['claimed'] },
  otc_receipt_event: { category: 'business', label: '银行流水操作', permission: claimRead,
    actor: '流水经办人', statuses: ['unclaimed', 'disabled'] },
  rule_rule_version: { ...ruleHistory, label: '业务规则版本', actor: '保存人', statuses: ['recorded'] },
  rule_guide_version: { ...ruleHistory, label: '场景指导书版本', actor: '保存人', statuses: ['recorded'] },
  rule_rule_event: { ...ruleHistory, label: '规则审批与变更', actor: '操作人', statuses: ruleStates },
  rule_guide_event: { ...ruleHistory, label: '指导书审批与变更', actor: '操作人', statuses: ruleStates },
  rule_exception: { ...exceptionHistory, label: '本单特批', actor: '登记人', statuses: ['active', 'expired', 'revoked'] },
  rule_exception_revoked: { ...exceptionHistory, label: '特批撤销', actor: '撤销人', statuses: ['revoked'] },
  harness_proposal: { category: 'business', label: '提案处置', actor: '处置人', permission: 'harness:read',
    authorize: (profile) => !profile.is_fde_admin,
    statuses: ['pending', 'snoozed', 'approved', 'rejected', 'excepted', 'resolved'] },
  im_provider: { ...imHistory, label: '办公平台配置', actor: '配置人', statuses: ['enabled', 'disabled'] },
  im_sync: { ...imHistory, label: '通讯录同步', actor: '发起人', statuses: ['running', 'succeeded', 'failed', 'superseded', 'cancelled'] },
  im_binding: { ...imHistory, label: '账号绑定与停用', actor: '操作人', statuses: ['active', 'disabled'] },
  im_delivery: { ...imHistory, label: '原卡投递', actor: '投递人',
    statuses: ['sent', 'failed', 'uncertain', 'review_required', 'awaiting_code', 'read_latest'] },
  im_receipt: { ...imHistory, label: '原卡回执', actor: '操作人',
    statuses: ['pending', 'refreshed', 'unavailable', 'uncertain', 'expired', 'failed', 'superseded'] },
  im_replay: { ...imHistory, label: '回放与影子评测', actor: '发起人', statuses: ['passed', 'failed'] },
  im_sandbox: { ...imHistory, label: '办公平台联调', actor: '创建人', statuses: ['awaiting_config'] },
  external_run: { ...actionHistory, label: '外部动作', statuses: actionStates },
  external_run_event: { ...actionHistory, label: '外部动作步骤', statuses: actionStates },
  external_connector: { ...imHistory, label: '外部连接器版本', actor: '配置人', statuses: ['bound', 'enabled', 'disabled'] },
  external_control: { ...actionHistory, label: '放权与熔断', statuses: ['halted', 'released'] },
  margin_change: { category: 'business', label: '订单毛利变更', actor: '操作人', permission: 'margin:read',
    authorize: (profile) => !profile.is_fde_admin, statuses: ['costs', 'policy', 'decided', 'revenue_source', 'snapshot'] },
  transfer_record: { ...imHistory, label: '迁厂配置包', actor: '经办人',
    statuses: ['exported', 'preview', 'conflict', 'applied', 'unchanged'] },
  exploration_asset: { category: 'business', label: '经营查证路径', actor: '保存人', permission: 'exploration:read',
    authorize: (profile) => !profile.is_fde_admin, statuses: ['pending', 'active', 'disabled', 'deleted'] },
  report: { category: 'business', label: '已保存报告', permission: reportRead,
    actor: '保存人', statuses: ['fulfillment', 'receivables'] },
  report_share: { category: 'business', label: '报告分享记录', permission: reportRead,
    actor: '分享操作人', statuses: ['analytics.report.share', 'analytics.report.revoke'] },
  question: { category: 'business', label: '历史问答', permission: 'knowledge:read',
    actor: '提问人', statuses: ['answered'] },
  audit: { category: 'audit', label: '审计日志', permission: 'system:audit:read', actor: '操作人' },
} satisfies Record<string, Source>;

export type Kind = keyof typeof sources;
export const kinds = Object.keys(sources) as Kind[];
export const categoryOrder = Object.keys(categories) as Category[];
export const historyPermissions = [...new Set(kinds.map((kind) => sources[kind].permission))].filter((code) => code !== 'fde');

export function availableHistory(profile: Profile, pool = kinds) {
  return pool.filter((kind) => {
    const source: Source = sources[kind];
    return (profile.is_fde_admin || profile.permissions?.includes(source.permission) === true)
      && (source.authorize?.(profile) ?? true);
  });
}

export const historyAllowed = (profile: Profile) => availableHistory(profile).length > 0;

export function historyStatuses(available: Kind[]) {
  return [...new Set(available.flatMap((kind) => (sources[kind] as Source).statuses ?? []))];
}

const statuses: Record<string, string> = {
  completed: '已完成', processing: '处理中', failed: '失败', published: '已生效',
  pending: '待确认', confirmed: '已确认', PENDING: '待审批', CONFIRMED: '已批准', REJECTED: '已驳回',
  recorded: '已登记', registered: '已登记', answered: '已答复',
  disabled: '已停用', negotiated: '协商变更', claimed: '已认领', unclaimed: '待认领',
  created: '登记承诺', updated: '修改', imported: '登记流水', progress: '更新分段进度',
  contact_added: '新增联系人', contact_closed: '结束联系人任期',
  shipped_quantity: '按发货数量', signed_quantity: '按签收数量',
  active: '启用', inactive: '停用', defined: '已声明', recalculated: '已重算',
  signed_amount: '签约金额净额', positive_signed_amount: '仅正向签约金额',
  net_amount: '实到回款扣除退款', positive_receipts: '仅正向回款',
  fulfillment: '履约分析', receivables: '回款分析',
  'analytics.report.share': '分享报告', 'analytics.report.revoke': '撤回分享',
  draft: '草案', returned: '退回微调', declined: '暂不启用', expired: '已到期', revoked: '已撤销',
  snoozed: '已暂缓', approved: '已批准', rejected: '已驳回', excepted: '本单特批', resolved: '风险已解除',
  enabled: '已启用', running: '执行中', succeeded: '已完成', superseded: '已被替代', sent: '已发送',
  uncertain: '结果待确认', review_required: '待复核', refreshed: '已刷新', unavailable: '不可用',
  passed: '通过', awaiting_config: '待配置',
  cancelled: '已取消', awaiting_code: '等待原卡取码', read_latest: '请查看最新提案',
  activate: '激活启用', decline: '暂不启用', return: '退回微调', submit: '提交', disable: '停用',
  approve: '批准生效', reject: '驳回', exception: '本单特批', transfer: '转交', snooze: '暂缓',
  resumed: '恢复待办', reminded: '已提醒', escalated: '已升级',
  shadow: '影子运行', replay: '历史回放', replayed: '已回放', controlled: '受控执行', stop: '待拍板',
  compensation: '待补偿', queued: '待执行', bound: '已绑定', halted: '已熔断', released: '未熔断',
  costs: '成本补录', policy: '毛利口径', decided: '财务复核', revenue_source: '收入来源', snapshot: '月末封存',
  exported: '已导出', preview: '待预览确认', conflict: '存在冲突', applied: '已导入', unchanged: '没有变化',
  deleted: '已删除',
};

export const statusLabel = (value: string) => statuses[value] ?? value;
export const historyDate = (value: string) => new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
