import { readOverview } from '../analytics/api';
import { reportRead } from '../analytics/reports/api';
import { canReadMapping } from '../ontology/mapping/types';
import { canReadRulings } from '../ontology/rulings/types';
import { claimRead, deliveryRead } from '../otc/api';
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
};

export const statusLabel = (value: string) => statuses[value] ?? value;
export const historyDate = (value: string) => new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
