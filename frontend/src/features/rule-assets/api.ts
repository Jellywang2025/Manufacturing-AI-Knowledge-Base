import type { Api } from '../../lib/api';

export const rulesPath = '/knowledge/rule-assets';
export const rulesRead = 'rules:read';
export const rulesActivate = 'rules:activate';
export const ledgerField = (workspace: number, name: string, field: string) => `rules.${workspace}.${name}.${field}`;
export type Kind = 'rule' | 'guide';
export type Risk = 'receivable' | 'commitment';
export type Metric = 'amount_due' | 'days_overdue' | 'priority' | 'days_late' | 'promise_invalid';
export type Operator = 'eq' | 'ne' | 'gt' | 'gte' | 'lt' | 'lte';
export type Phase = 'query' | 'diagnose' | 'advise';
export type Activation = 'activate' | 'decline' | 'return';
export type Condition = { metric: Metric; operator: Operator; threshold: string | boolean };
export type RuleContent = { groups: Condition[][]; action: 'trigger' | 'observe'; level: 'normal' | 'high' };
export type GuideStep = { phase: Phase; title: string; instruction: string; skill_template: string };
export type GuideContent = { steps: GuideStep[] };
export type Content = RuleContent | GuideContent;

export type AssetFields = { title: string; summary: string; kind: Kind; object_type: Risk; content: Content };
export type Asset = Omit<AssetFields, 'content'> & {
  id: number; version: number; active_version: number | null; status: string; source: string; updated_at: string;
};
export type AssetDetail = Asset & { content: Content };
export type ActivationCard = Omit<Asset, 'id' | 'active_version' | 'source' | 'updated_at'> & {
  asset_id: number; created_at: string;
};
export type AssetVersion = {
  id: number; version: number; title: string; summary: string; content: Content; actor_id: number; created_at: string;
};
export type AssetEvent = {
  id: number; version: number; title: string; status: string; action: string; reason?: string; actor_id: number; created_at: string;
};
export type AssetEventDetail = AssetEvent & { snapshot: AssetVersion };
export type OrderException = {
  id: number; risk: Risk; object_id: string; expires_on: string; status: string;
  created_at: string; reason?: string; proposal_id: number; proposed_asset_id?: number;
  revoked_at?: string; actor_id: number; revoked_by?: number;
};
export type IndustryRule = Pick<AssetFields, 'title' | 'summary' | 'object_type'> & { content: RuleContent };
export type Page<T> = { items: T[]; total: number; limit: number; offset: number };

export const riskNames: Record<Risk, string> = { receivable: '回款原单', commitment: '交付承诺' };
export const metricNames: Record<Metric, string> = {
  amount_due: '未收金额（元）', days_overdue: '逾期天数（临期为负）',
  priority: '重点订单', days_late: '延期天数', promise_invalid: '承诺失效',
};
export const riskMetrics: Record<Risk, Metric[]> = {
  receivable: ['amount_due', 'days_overdue'],
  commitment: ['priority', 'days_late', 'promise_invalid'],
};
export const flagMetric = (metric?: Metric) => metric === 'priority' || metric === 'promise_invalid';
export const operatorNames: Record<Operator, string> = {
  eq: '等于', ne: '不等于', gt: '大于', gte: '大于等于', lt: '小于', lte: '小于等于',
};
export const phaseNames: Record<Phase, string> = { query: '问数', diagnose: '问因', advise: '问策' };
export const statusNames: Record<string, string> = {
  draft: '草案', pending: '待激活', returned: '退回微调', declined: '暂不启用',
  active: '已启用', disabled: '已停用', expired: '已到期', revoked: '已撤销',
};
export const actionNames: Record<string, string> = {
  create: '新建草案', edit: '修订', submit: '提交', activate: '激活启用',
  return: '退回微调', decline: '暂不启用', disable: '停用',
};
export const dateLabel = (value: string) => new Date(value).toLocaleString('zh-CN', {
  timeZone: 'Asia/Shanghai', hour12: false,
});

export function saveAsset(api: Api, form: AssetFields, existing?: AssetDetail) {
  const { title, summary, content, kind, object_type } = form;
  if (existing) return api<ActivationCard>(`${rulesPath}/${existing.id}`, {
    method: 'PATCH', body: { title, summary, content, version: existing.version },
  });
  return api<ActivationCard>(rulesPath, { method: 'POST', body: { title, summary, content, kind, object_type } });
}
