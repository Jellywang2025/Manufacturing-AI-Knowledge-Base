import type { Api } from '../../../lib/api';
import type { SourceLine } from '../review/api';

export const exploration = '/exploration';
export const assetsPath = exploration + '/assets';

export type Ask = { question: string; space_id?: number; follow_up?: string };
export type Step = {
  tool: string; label: string; business_date?: string; order_no?: string; region?: string; customer?: string;
  period?: string; basis?: string; include_expedite?: boolean | null; comparison?: boolean; space_id?: number;
  policy_version?: number | null; comparison_period?: string | null;
};
export type Gap = { type: 'data_gap'; label: string; needed?: string[] };
export type Plan = { plan: Step[]; limitations: string[]; follow_up: string | null; guidance?: Gap | null };
export type Draft = {
  order_no: string;
  action: 'pause_shipment' | 'mark_high_risk';
  fact_version: string;
  idempotency_key: string;
};
export type Receipt = { proposal_id: number; version: number; fact_version: string; status: 'pending' };
export type Evidence = {
  source: string;
  record_id?: string | number;
  order_no?: string;
  contract_no?: string;
  document_id?: number;
  space_id?: number;
  evidence_id?: number;
  filename?: string;
  page_no?: number;
  bbox?: SourceLine['bbox'] | null;
  excerpt?: string;
  context?: string;
  document_version?: string;
  contract?: string;
  certificates?: string[];
  read_only?: boolean;
  title?: string;
};
export type Metric = { code: string; value: string | null; unit: string };
export type ChartItem = { code: string; label: string; value: string | null };
export type Result = Plan & {
  status: 'ok' | 'partial' | 'missing' | 'restricted' | 'timeout';
  answer: string;
  metrics: Metric[];
  evidence: Evidence[];
  chart?: ChartItem[];
  draft: Draft | null;
  saveable?: string[];
};
export type Asset = {
  id: number; kind: 'guide' | 'monitor'; title: string; status: string; version: number;
  guide_id: number | null; created_at: string; updated_at: string;
  next_run_at?: string | null; last_run_at?: string | null; last_run_status?: string | null;
  authorization_expires_at?: string | null;
  daily?: boolean;
};
export type Entry = {
  id: number; version: number; status: string; at: string;
  actor_id: number | null;
};
export type EntryDetail = Entry & { before?: Asset | null; after?: Asset };
export type Page<T> = { items: T[]; total: number; offset: number; limit: number };
type ObservationStatus = Result['status'] | 'changed' | 'reauthorize' | 'unknown';
export type RunHistoryObservation = { at: string; status: ObservationStatus };
export type Observation = { at: string; status: string; id: number; metrics: (Metric & { label: string })[] };
export type ObservationPage = Page<Observation | RunHistoryObservation> & { authorization?: string };

export function hasObservationDetails(row: Observation | RunHistoryObservation): row is Observation {
  return 'id' in row && Number.isSafeInteger(row.id) && 'metrics' in row && Array.isArray(row.metrics);
}

export function observationsPath(id: number, limit: number, offset = 0) {
  return `${assetsPath}/${id}/observations?limit=${limit}&offset=${offset}`;
}

export async function post<T>(api: Api, path: string, body: object, signal?: AbortSignal) {
  const response = await api<T>(path, { method: 'POST', body, signal });
  signal?.throwIfAborted();
  return response;
}

export function workspaceUrl(path: string, workspace?: number, extra: Record<string, string> = {}) {
  const params = new URLSearchParams(extra);
  if (workspace !== undefined) params.set('workspace', String(workspace));
  return params.size ? path + '?' + params.toString() : path;
}
