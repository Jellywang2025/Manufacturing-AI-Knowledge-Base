import type { PageContext } from '../../routes/page';
import { deliveriesPath, receiptsPath } from '../otc/api';
import { categoryOrder, kinds, sources, type Category, type Kind } from './catalog';

export type HistoryRow = {
  category: Category; kind: Kind; id: string | number; title: string; status: string;
  created_at: string; actor_id: number | null; parent_id: number | null;
};
export type HistoryPageData = { items: HistoryRow[]; total: number; limit: number; offset: number };
export type Changes = { before?: Record<string, unknown>; after?: Record<string, unknown> };
export type AuditRow = {
  id: number; action: string; action_label: string; user_id: number | null; actor_name: string | null;
  created_at: string; ip: string | null; request_id: string | null; resource_id: number | null; diff: Changes | null;
};

export const auditPath = '/system/audit-logs';
export type AuditCategory = 'enterprise_mcp_calls';
export const historyQuery = (name: string) => 'history.' + name;
const field = historyQuery;

export function historyNumber(value: string | null, max = 2_147_483_647) {
  if (!value || !/^[1-9]\d*$/.test(value)) return;
  const number = Number(value);
  if (number <= max && String(number) === value) return number;
}

export function historyWorkspaceAddress(search: URLSearchParams, context: PageContext) {
  const values = search.getAll('workspace');
  const selected = String(context.workspace?.id);
  const denied = context.wrongWorkspace || values.some((value) => historyNumber(value) !== undefined && value !== selected
    && (!context.profile.is_fde_admin || !context.workspaces.some(({ id }) => String(id) === value)));
  return {
    denied: denied || (values.length === 1 && historyNumber(values[0]) !== undefined && values[0] !== selected),
    invalid: values.length > 1 || (values.length === 1 && historyNumber(values[0]) === undefined),
  };
}

export function historyTargetDenied(search: URLSearchParams, available: Kind[]) {
  const categories = search.getAll(field('category'));
  const types = [...search.getAll(field('kind')), ...search.getAll(field('record'))];
  return categoryOrder.some((category) => categories.includes(category) && !available.some((kind) => kindCategory(kind) === category))
    || kinds.some((kind) => types.includes(kind) && !available.includes(kind));
}

export function readHistoryRestore(search: URLSearchParams) {
  const restore = search.getAll(field('restore'));
  const peer = search.getAll(field('restorePeer'));
  const requested = Boolean(restore.length || peer.length);
  if (!requested) return { requested, invalid: false };
  const id = historyNumber(restore[0] ?? null);
  const pairedId = historyNumber(peer[0] ?? null);
  if (restore.length !== 1 || id === undefined || peer.length > 1
    || (peer.length === 1 && (pairedId === undefined || pairedId === id))) return { requested, invalid: true };
  return { requested, invalid: false, id, pairedId };
}

export const historySizes = [20, 50, 100];
const historySorts = ['created_at:asc', 'created_at:desc'] as const;
export type HistorySort = (typeof historySorts)[number];

export function readHistorySort(search: URLSearchParams) {
  const raw = search.get(field('sort'));
  const sort = historySorts.find((value) => value === raw);
  return { sort, invalid: raw !== null && sort === undefined };
}

export function historyPaging(search: URLSearchParams) {
  const sizeValue = search.get(field('size'));
  const pageValue = search.get(field('page'));
  const requestedSize = historyNumber(sizeValue);
  const supportedSize = requestedSize !== undefined && historySizes.includes(requestedSize);
  const limit = supportedSize ? requestedSize : 20;
  const requestedPage = historyNumber(pageValue, Math.floor(2_147_483_647 / limit) + 1);
  const page = requestedPage ?? 1;
  const invalid = (sizeValue !== null && !supportedSize) || (pageValue !== null && requestedPage === undefined);
  return { page, limit, offset: (page - 1) * limit, invalid };
}

export const historyFilterFields = ['q', 'status', 'actor', 'from', 'to'] as const;
type HistoryFilterField = (typeof historyFilterFields)[number];
export type HistoryFilterValues = Partial<Record<HistoryFilterField, string>>;
type HistoryFilterInput = Partial<Record<HistoryFilterField, string | null>>;
type HistoryFilterErrors = Partial<Record<HistoryFilterField, string>>;

const dayStart = 'T00:00:00+08:00';
const dayEnd = 'T23:59:59.999999+08:00';
const unsupportedText = /[\p{Cc}\u2028\u2029]/u;

function historyDay(value: string | null | undefined, boundary: string) {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000-')) return;
  const calendar = new Date(value + 'T00:00:00Z');
  if (Number.isNaN(calendar.getTime()) || calendar.toISOString().slice(0, 10) !== value) return;
  const utcYear = new Date(value + boundary).getUTCFullYear();
  if (utcYear >= 1 && utcYear <= 9999) return value;
}

function singleLine(value: string | null | undefined, limit: number) {
  if (!value || unsupportedText.test(value)) return;
  const clipped = value.trim().slice(0, limit);
  if (!clipped) return;
  // 统一为请求编码的字符串，保留旧截断位置产生的替代字符及末尾空格。
  return new URLSearchParams({ value: clipped }).get('value') ?? undefined;
}

export function normalizeHistoryFilters(input: HistoryFilterInput, audit: boolean, statuses: readonly string[]) {
  const status = singleLine(input.status, audit ? 80 : 120);
  const values: HistoryFilterValues = {
    q: singleLine(input.q, 120),
    status: audit || (status !== undefined && statuses.includes(status)) ? status : undefined,
    actor: historyNumber(input.actor ?? null)?.toString(),
    from: historyDay(input.from, dayStart),
    to: historyDay(input.to, dayEnd),
  };
  const messages: Record<HistoryFilterField, string> = {
    q: '关键词须为非空单行文本，不能含换行或控制字符',
    status: audit ? '动作代码须为非空单行文本，不能含换行或控制字符' : '请选择当前台账支持的状态',
    actor: '请输入 1 至 2147483647 的规范整数编号',
    from: '开始日期须为有效日历日期，且东八区起点转 UTC 后可表示',
    to: '结束日期须为有效日历日期，且东八区终点转 UTC 后可表示',
  };
  const errors: HistoryFilterErrors = {};
  for (const name of historyFilterFields) {
    if (input[name] != null && values[name] === undefined) errors[name] = messages[name];
  }
  if (values.from && values.to && values.from > values.to) errors.to = '开始日期不得晚于结束日期';
  return { values, errors };
}

export function readHistoryFilters(search: URLSearchParams, audit: boolean, statuses: readonly string[]) {
  const input = Object.fromEntries(historyFilterFields.map((name) => [name, search.get(field(name))]));
  return normalizeHistoryFilters(input, audit, statuses);
}

export function historyFilter(values: HistoryFilterValues, audit: boolean, auditCategory?: AuditCategory) {
  const params = new URLSearchParams();
  if (audit && auditCategory) params.set('category', auditCategory);
  const { actor, from, to, status, q } = values;
  if (actor) params.set(audit ? 'user_id' : 'actor_id', actor);
  if (from) params.set(audit ? 'start_at' : 'from', from + dayStart);
  if (to) params.set(audit ? 'end_at' : 'to', to + dayEnd);
  if (status) params.set(audit ? 'action' : 'status', status);
  if (q) params.set('q', q);
  return params;
}

export type HistorySelection = { kind: Kind; id: string; parent: number | undefined };

function validContractRecordId(id: string) {
  // 合同详情契约要求 Base64URL 编码的合同号及小写十六进制指纹。
  if (id.length > 705) return false;
  const match = /^([A-Za-z0-9_-]{1,640})\.[0-9a-f]{64}$/.exec(id);
  if (!match || match[0] !== id) return false;
  try {
    const bytes = Uint8Array.from(atob(match[1].replaceAll('-', '+').replaceAll('_', '/')), (byte) => byte.charCodeAt(0));
    const number = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    const length = [...number].length;
    return length >= 1 && length <= 120;
  } catch {
    return false;
  }
}

export function readSelection(search: URLSearchParams, allowed: Kind[]): HistorySelection | undefined {
  const kind = allowed.find((item) => item === search.get(field('record')));
  const id = search.get(field('id'));
  if (!kind || !id || (kind === 'contract' ? !validContractRecordId(id) : !historyNumber(id))) return;
  return { kind, id, parent: historyNumber(search.get(field('parent'))) };
}

export function setSelection(search: URLSearchParams, row?: HistoryRow) {
  search.delete(field('record'));
  search.delete(field('id'));
  search.delete(field('parent'));
  if (!row) return;
  search.set(field('record'), row.kind);
  search.set(field('id'), String(row.id));
  if (row.parent_id !== null) search.set(field('parent'), String(row.parent_id));
}

export function detailPath(workspace: number, { kind, id, parent }: HistorySelection, auditCategory?: AuditCategory) {
  const exact = (path: string, param: string, value = id) => path + '?' + new URLSearchParams({ [param]: value });
  switch (kind) {
    case 'quality_check': return '/ingestion/quality/checks/' + id;
    case 'batch': return '/ingestion/batches/' + id;
    case 'mapping_version': return '/ontology/mappings/versions/' + id;
    case 'object_version': return parent ? exact('/ontology/objects/' + parent + '/versions', 'version_id') : null;
    case 'form_entry': return parent ? '/ontology/forms/' + parent + '/entries/' + id : null;
    case 'ruling_card': return '/ontology/rulings/' + id;
    case 'ruling_version': return parent ? exact('/ontology/rulings/' + parent + '/versions', 'version_id') : null;
    case 'metric_card': return '/ontology/metrics/' + id;
    case 'metric_spec': return '/ontology/metrics/specs/' + id;
    case 'metric_version': return parent ? exact('/ontology/metrics/' + parent + '/versions', 'version_id') : null;
    case 'metric_snapshot': return parent ? exact('/ontology/metrics/' + parent + '/snapshots', 'snapshot_id') : null;
    case 'governance_draft': return '/services/mcp/fde/drafts/' + id;
    case 'data_gap_supplement': return parent ? exact('/ingestion/data-gaps/' + parent + '/supplements', 'supplement_id') : null;
    case 'settlement_revision': return '/workspaces/' + workspace + '/history/settlement-revisions/' + id;
    case 'ocr_calibration': return parent ? exact('/knowledge/documents/' + parent + '/calibration-logs', 'log_id') : null;
    case 'contract': return exact('/knowledge/contracts', 'record_id');
    case 'otc_commitment_reschedule': return parent ? deliveriesPath + '/' + parent : null;
    case 'otc_commitment_event': return parent ? deliveriesPath + '/' + parent + '/events/' + id : null;
    case 'otc_bank_claim': return parent ? receiptsPath + '/' + parent + '/claims' : null;
    case 'otc_receipt_event': return parent ? receiptsPath + '/' + parent + '/events/' + id : null;
    case 'rule_rule_version': case 'rule_guide_version':
      return parent ? '/knowledge/rule-assets/' + parent + '/version-entries/' + id : null;
    case 'rule_rule_event': case 'rule_guide_event':
      return parent ? '/knowledge/rule-assets/' + parent + '/events/' + id : null;
    case 'rule_exception': case 'rule_exception_revoked': return '/knowledge/rule-assets/exceptions/' + id;
    case 'harness_proposal': return parent ? '/harness/proposals/' + parent + '/history/' + id : null;
    case 'external_run': return '/external-actions/runs/' + id;
    case 'external_run_event': return parent ? '/external-actions/runs/' + parent + '/history/' + id : null;
    case 'external_connector': return parent ? '/external-actions/connectors/' + parent + '/history/' + id : null;
    case 'external_control': return '/external-actions/control/history/' + id;
    case 'margin_change': return '/margin/history/' + id;
    case 'transfer_record': return '/transfer-pack/history/' + id;
    case 'exploration_asset': return parent ? '/exploration/assets/' + parent + '/history/' + id : null;
    case 'im_provider': case 'im_sync': case 'im_binding': case 'im_delivery':
    case 'im_receipt': case 'im_replay': case 'im_sandbox': return '/im/history/' + id;
    case 'report': return '/analysis/reports/' + id;
    case 'report_share': return parent ? exact('/analysis/reports/' + parent + '/share-history', 'event_id') : null;
    case 'question': return parent ? '/knowledge/spaces/' + parent + '/questions/' + id : null;
    case 'audit': return auditCategory ? exact(auditPath + '/' + id, 'category', auditCategory) : auditPath + '/' + id;
  }
}

export const kindCategory = (kind: Kind) => sources[kind].category;

export async function downloadAudit(context: PageContext, filter: URLSearchParams, request: AbortSignal) {
  if (!context.workspace || !context.allows('system:audit:read')) return;
  const csv = await context.api<Blob>(auditPath + '/export?' + filter, {
    signal: request,
    blob: { mediaType: 'text/csv', errorMessage: '无法导出当前筛选范围的审计记录' },
  });
  context.signal.throwIfAborted();
  request.throwIfAborted();
  const url = URL.createObjectURL(csv);
  const file = document.createElement('a');
  file.href = url;
  file.download = 'audit-logs.csv';
  document.body.append(file);
  file.click();
  file.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
