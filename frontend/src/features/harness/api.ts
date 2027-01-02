export type Risk = 'receivable' | 'commitment' | 'external' | 'margin' | 'assistant';
export type Action = 'approve' | 'reject' | 'exception' | 'transfer' | 'snooze';
export type Activation = 'activate' | 'decline' | 'return';

export type Proposal = {
  kind: 'proposal';
  workspace_id: number;
  proposal_id: number;
  version: number;
  risk: Risk;
  object_id: string;
  fact_version: string;
  assignee_id: number;
  status: string;
  level: string;
  facts: Record<string, unknown>;
  impact: Record<string, unknown>;
  options: { label: string; action: string }[];
  actions: Action[];
};

export type Gate = {
  kind: 'asset' | 'fde' | 'ruling' | 'supplement' | 'ocr' | 'followup';
  id: number;
  title: string;
  url: string;
  status: string;
  created_at: string;
};
export type AssetGate = Gate & {
  kind: 'asset';
  workspace_id: number;
  asset_kind: 'rule' | 'guide';
  asset_id: number;
  version: number;
  summary: string;
};
export type InboxItem = Proposal | Gate | AssetGate;
export type InboxPageData = { items: InboxItem[]; total: number; limit: number; offset: number };
export type DecisionReceipt = { proposal_id: number; version: number; status: string; message: string; event_id: string };

export const inboxPath = '/harness/inbox';
export const decisionPath = (id: number, channel: 'web' | 'assistant') =>
  `/harness${channel === 'assistant' ? '/assistant' : ''}/proposals/${id}/decisions`;
export const inboxPermissions = ['harness:read', 'rules:activate', 'ontology:ruling:confirm',
  'ingestion:gap:read', 'knowledge:manage', 'analytics:overview:read', 'otc:commitment:read'];
export const riskLabels: Record<Risk, string> = {
  receivable: '应收回款', commitment: '交付承诺', external: '外部动作', margin: '低毛利订单', assistant: '经营助手提案',
};
export const statusLabels: Record<string, string> = {
  pending: '待拍板', snoozed: '已暂缓', approved: '已批准', rejected: '已驳回',
  excepted: '本单特批', resolved: '风险已解除', completed: '跟进已完成',
  unassigned: '待分派',
};
