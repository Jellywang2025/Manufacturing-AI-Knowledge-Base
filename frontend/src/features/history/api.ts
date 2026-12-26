import { ApiError, scopedSignal } from '../../lib/api';
import type { PageContext } from '../../routes/page';
import { sources, type Category, type Kind } from './catalog';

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
  if (number <= max) return number;
}

export const historySizes = [20, 50, 100];
export function historyPaging(search: URLSearchParams) {
  const requested = historyNumber(search.get(field('size')));
  const limit = requested && historySizes.includes(requested) ? requested : 20;
  const page = historyNumber(search.get(field('page')), Math.floor(2_147_483_647 / limit) + 1) ?? 1;
  return { page, limit, offset: (page - 1) * limit };
}

function dayBoundary(value: string, end: boolean) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return;
  const day = new Date(value + 'T00:00:00Z');
  if (Number.isNaN(day.getTime()) || day.toISOString().slice(0, 10) !== value) return;
  return value + (end ? 'T23:59:59.999999' : 'T00:00:00') + '+08:00';
}

export function historyFilter(search: URLSearchParams, audit: boolean, auditCategory?: AuditCategory) {
  const params = new URLSearchParams();
  if (audit && auditCategory) params.set('category', auditCategory);
  const actor = historyNumber(search.get(field('actor')));
  const from = dayBoundary(search.get(field('from')) ?? '', false);
  const to = dayBoundary(search.get(field('to')) ?? '', true);
  const status = search.get(field('status'))?.trim().slice(0, audit ? 80 : 120);
  const keyword = search.get(field('q'))?.trim().slice(0, 120);
  if (actor) params.set(audit ? 'user_id' : 'actor_id', String(actor));
  if (from) params.set(audit ? 'start_at' : 'from', from);
  if (to) params.set(audit ? 'end_at' : 'to', to);
  if (status) params.set(audit ? 'action' : 'status', status);
  if (keyword) params.set('q', keyword);
  return params;
}

export type HistorySelection = { kind: Kind; id: string; parent: number | undefined };
export function readSelection(search: URLSearchParams, allowed: Kind[]): HistorySelection | undefined {
  const kind = allowed.find((item) => item === search.get(field('record')));
  const id = search.get(field('id'));
  if (!kind || !id || (kind === 'contract' ? id.length > 2048 : !historyNumber(id))) return;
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
    case 'ruling_card': return '/ontology/rulings/' + id;
    case 'ruling_version': return parent ? exact('/ontology/rulings/' + parent + '/versions', 'version_id') : null;
    case 'governance_draft': return '/services/mcp/fde/drafts/' + id;
    case 'data_gap_supplement': return parent ? exact('/ingestion/data-gaps/' + parent + '/supplements', 'supplement_id') : null;
    case 'settlement_revision': return '/workspaces/' + workspace + '/history/settlement-revisions/' + id;
    case 'ocr_calibration': return parent ? exact('/knowledge/documents/' + parent + '/calibration-logs', 'log_id') : null;
    case 'contract': return exact('/knowledge/contracts', 'record_id');
    case 'report': return '/analysis/reports/' + id;
    case 'report_share': return parent ? exact('/analysis/reports/' + parent + '/share-history', 'event_id') : null;
    case 'question': return parent ? '/knowledge/spaces/' + parent + '/questions/' + id : null;
    case 'audit': return auditCategory ? exact(auditPath + '/' + id, 'category', auditCategory) : auditPath + '/' + id;
  }
}

export const kindCategory = (kind: Kind) => sources[kind].category;

export async function downloadAudit(context: PageContext, filter: URLSearchParams, request: AbortSignal) {
  if (!context.workspace || !context.allows('system:audit:read')) return;
  const headers = new Headers({
    Accept: 'text/csv', Authorization: 'Bearer ' + context.token, 'X-Workspace-Id': String(context.workspace.id),
  });
  const signal = scopedSignal(context.signal, request);
  signal.throwIfAborted();
  const response = await fetch('/api/v1' + auditPath + '/export?' + filter, {
    headers, signal, cache: 'no-store', redirect: 'error',
  });
  signal.throwIfAborted();
  if (!response.ok || !response.headers.get('Content-Type')?.startsWith('text/csv')) {
    if (response.status === 401) context.logout();
    throw new ApiError(response.status, '无法导出当前筛选范围的审计记录');
  }
  const csv = await response.blob();
  signal.throwIfAborted();
  const url = URL.createObjectURL(csv);
  const file = document.createElement('a');
  file.href = url;
  file.download = 'audit-logs.csv';
  document.body.append(file);
  file.click();
  file.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
