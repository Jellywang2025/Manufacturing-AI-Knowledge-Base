import type { Api } from '../../lib/api';

export const root = '/external-actions';
export const permissions = {
  read: 'external:read', submit: 'external:submit', approve: 'external:approve',
  breaker: 'external:breaker', reconcile: 'external:reconcile',
};

export const modes = { replay: '历史回放', shadow: '影子运行', controlled: '受控放行' } as const;
export const runStatus = {
  replayed: '已回放', shadow: '影子记录', stop: '待拍板', queued: '已入队',
  running: '派发中', compensation: '待核平', completed: '已完成', rejected: '已驳回',
} as const;
export const stepStatus = {
  pending: '待派发', dispatching: '派发中', succeeded: '已确认', failed: '失败', unknown: '待查证',
} as const;
export const connectorStatus: Record<string, string> = {
  created: '已新建', edited: '已编辑', verified: '已核验', disabled: '已停用',
  verification_failed: '核验失败', bound: '已绑定预览',
};
export const eventStatus: Record<string, string> = {
  submitted: '提交动作', approved: '批准入队', rejected: '驳回动作', stopped: '转人工拍板',
  dispatching: '登记派发', receipt: '记录回执', interrupted: '派发中断',
  rechecking: '开始核查', reconciled: '完成核平', still_pending: '继续待核',
  recovered: '已重新核算',
  absence_confirmed: '目标已确认无效果', retrying: '登记单步补办',
};
export const actionLabels: Record<string, string> = {
  bitable_write: '飞书多维表补录', kingdee_draft: '金蝶订单草稿', kingdee_notice: '金蝶协作通知',
  wecom_todo: '企微待办', wecom_card: '企微卡片', feishu_approval: '飞书审批',
  dingtalk_todo: '钉钉待办', dingtalk_card: '钉钉卡片', openapi_notify: 'OpenAPI 通知',
  webhook_notify: 'Webhook 通知',
};
export type Mode = keyof typeof modes;
export type Control = { version: number; mode: Mode; halted: boolean };
export type Template = { kind: string; name: string; tier: 1 | 2; actions: string[]; fields: Record<string, string>; executable: boolean; preset?: Record<string, string> };
export type Connector = { id: number; version: number; code: string; kind: string; name: string; target_label?: string; enabled: boolean; verified: boolean; created_at: string };
export type ConnectorDetail = Connector & { settings: Record<string, unknown> };
export type Step = {
  id: number; status: keyof typeof stepStatus; action: string; connector_id: number; connector_version: number;
  external_no: string | null; receipt_no: string | null; error: string | null; owner_id: number | null; owner_name?: string | null;
  can_retry?: boolean;
  reviewing_absence?: boolean;
};
export type Run = {
  id: number; version: number; amount: string | null; mode: Mode; status: keyof typeof runStatus;
  order_no: string; contract_no: string | null; proposal_id: number | null; stop_reason: string | null;
  created_at: string; steps: Step[];
  can_recover?: boolean;
  evaluation?: { as_of?: string; message?: string; reason?: string; decision?: 'review' | 'eligible';
    facts?: { contract_no: string; amount: string }; comparison?: { status: 'pending' | 'compared'; decision?: 'approved' | 'rejected' } };
};
export type Grant = {
  id: number; connector_id: number; action: string; max_amount: string; expires_at: string; status: 'active' | 'revoked' | 'expired';
  connector_version: number; created_at: string; revoked_at?: string | null; actor_id: number;
};
export type Page<T> = { items: T[]; total: number; limit: number; offset: number };
export type History<T> = {
  id: number; version: number; status: string; created_at: string; event?: string; snapshot: T; before?: T | null;
};

export function post<T>(api: Api, path: string, body?: object) {
  return api<T>(root + path, { method: 'POST', body });
}

export function runColor(status: Run['status']) {
  if (status === 'completed') return 'success';
  if (status === 'compensation' || status === 'stop') return 'warning';
  if (status === 'queued' || status === 'running') return 'processing';
  if (status === 'rejected') return 'error';
  return 'default';
}

export const titleOf = (action: string) => actionLabels[action] ?? action;

export function dateLabel(value: string) {
  return new Date(value).toLocaleString('zh-CN', { hour12: false });
}

export function dateEnd(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) ? value + 'T23:59:59.999999+08:00' : undefined;
}

export function idOf(value: string | null) {
  if (!value || !/^[0-9]+$/.test(value)) return undefined;
  const id = Number(value);
  return Number.isSafeInteger(id) && id > 0 && id <= 2147483647 ? id : undefined;
}

export function options(labels: Record<string, string>) {
  return Object.entries(labels).map(([value, label]) => ({ value, label }));
}
