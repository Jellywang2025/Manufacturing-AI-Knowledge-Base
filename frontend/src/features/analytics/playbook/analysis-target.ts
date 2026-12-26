import { ApiError, type Api } from '../../../lib/api';
import { contractRecordsPath, type ContractRecord } from '../../knowledge/contracts/api';
import { endpoints as mappings, type VersionSummary } from '../../ontology/mapping/types';
import type { Evidence, Snapshot } from './api';

export type AnalysisTarget = { kind: 'order'; number: string }
  | { kind: 'contract'; number: string; recordId: string | null };
export type ContractFact = { index: number; documents: number[] };

export function scopedBusinessLink(path: string, query: URLSearchParams, workspace?: number | null) {
  if (workspace != null) query.set('workspace', String(workspace));
  return query.size ? path + '?' + query : path;
}

const orderCategories = new Set(['销售订单', '已确认延期', '临期未发齐', '发收有差异', '缺签收凭据']);
const microsPerSecond = 1_000_000;
const chinaOffsetMicros = 8 * 60 * 60 * microsPerSecond;

function clockMicros(clock: string) {
  const time = /^(\d{2})(?:(:?)(\d{2})(?:\2(\d{2}))?)?(?:[.,](\d+))?$/.exec(clock);
  if (!time) return undefined;
  const [, hour, , minute = '0', second = '0', fraction = ''] = time;
  const hours = Number(hour);
  const minutes = Number(minute);
  const seconds = Number(second);
  if (hours >= 24 || minutes >= 60 || seconds >= 60) return undefined;
  return ((hours * 60 + minutes) * 60 + seconds) * microsPerSecond + Number(fraction.slice(0, 6).padEnd(6, '0'));
}

function signingBusinessDay(value: string) {
  const parsed = /^(\d{4})(-?)(\d{2})\2(\d{2})(?:[Tt ](.+))?$/.exec(value.trim());
  if (!parsed) return undefined;
  const [, year, , month, date, timestamp] = parsed;
  const day = [year, month, date].join('-');
  const midnight = new Date(day + 'T00:00:00Z');
  if (year === '0000' || !Number.isFinite(midnight.getTime()) || midnight.toISOString().slice(0, 10) !== day) return undefined;
  if (!timestamp) return day;

  const zoneStart = timestamp.search(/[Z+-]/);
  const clock = clockMicros(zoneStart < 0 ? timestamp : timestamp.slice(0, zoneStart));
  if (clock === undefined) return undefined;
  if (zoneStart < 0) return day;

  const zone = timestamp.slice(zoneStart);
  const offset = zone === 'Z' ? 0 : /^[+-]/.test(zone) ? clockMicros(zone.slice(1)) : undefined;
  if (offset === undefined) return undefined;
  const signedOffset = zone.startsWith('-') ? -offset : offset;
  // 与仓库的业务日采用同一固定偏移，独立于运行浏览器的本地时区。
  const shifted = new Date(midnight.getTime() + Math.floor((clock + chinaOffsetMicros - signedOffset) / 1_000));
  if (shifted.getUTCFullYear() < 1 || shifted.getUTCFullYear() > 9999) return undefined;
  return shifted.toISOString().slice(0, 10);
}

export function matchingFacts(result: Snapshot, target: AnalysisTarget) {
  return result.rows.flatMap((row, index) => {
    if (row.number !== target.number) return [];
    if (target.kind === 'order' && !row.category.split(' · ').every((category) => orderCategories.has(category))) return [];
    return [{ row, index }];
  });
}

export async function verifyContractFact(
  result: Snapshot, target: Extract<AnalysisTarget, { kind: 'contract' }>,
  api: Api, mayReadLedger: boolean, signal: AbortSignal,
): Promise<ContractFact | undefined> {
  if (!target.recordId || result.scene !== 'receivables') return undefined;
  const matches = matchingFacts(result, target);
  if (!matches.length) return undefined;
  const settlementIndex = matches.length === 1 && result.evidence.some((item) =>
    item.kind === 'settlement' && item.contract_no === target.number && item.record_id === target.recordId)
    ? matches[0].index : undefined;
  const settlement = settlementIndex === undefined ? undefined : { index: settlementIndex, documents: [] };
  if (!mayReadLedger) return settlement;

  try {
    let total: string | null = null;
    const records = await api<ContractRecord[]>(contractRecordsPath(target.number) + '&limit=200', {
      signal, headers: (headers) => { total = headers.get('X-Total-Count'); },
    });
    const record = records.find((candidate) => candidate.id === target.recordId && candidate.contract_no === target.number);
    if (!record) return undefined;
    // 台账可能缺少签约日。该情况下仍须用本次分析的原单关系或精确补录核实事实。
    if (record.signed_date != null) {
      const signedDay = signingBusinessDay(record.signed_date);
      if (signedDay === undefined || signedDay > result.business_date) return undefined;
    }
    const [mapping] = await api<VersionSummary[]>(mappings + '/versions?limit=1', { signal });
    if (mapping?.id !== result.mapping_version_id) return settlement;
    // 台账识别物理来源，分析依据把实际采用的原单绑定到事实行。
    // 同号台账超出已核对范围或共享来源时，不使用这一来源消歧。
    const sameSource = (batch: number | string, number: string | null) =>
      Boolean(number && number === record.source_record_no && String(batch) === String(record.source_batch_id));
    const sourceUnique = total === String(records.length)
      && records.filter((candidate) => sameSource(candidate.source_batch_id, candidate.source_record_no)).length === 1;
    const facts = new Set(result.evidence.flatMap((item) =>
      item.kind === 'raw' && item.label === '合同台账' && item.business_no === target.number
        && item.fact_row_index != null && sameSource(item.batch_id, item.raw_doc_no)
        && matches.some(({ index }) => index === item.fact_row_index) ? [item.fact_row_index] : []));
    if (sourceUnique && facts.size > 1) return undefined;
    const sourceIndex = sourceUnique && facts.size === 1 ? [...facts][0] : undefined;
    if (settlementIndex !== undefined && sourceIndex !== undefined && settlementIndex !== sourceIndex) return undefined;
    const index = sourceIndex ?? settlementIndex;
    if (index !== undefined) return { index, documents: record.documents.map(({ id }) => id) };
  } catch (error) {
    signal.throwIfAborted();
    if (error instanceof ApiError && error.status === 401) throw error;
    return settlement;
  }
  return undefined;
}

export function relatedFactEvidence(result: Snapshot, target: AnalysisTarget, index: number, contract?: ContractFact): Evidence[] {
  return result.evidence.filter((item) => {
    if (item.kind === 'raw') return item.fact_row_index === index;
    if (target.kind !== 'contract' || contract?.index !== index || item.contract_no !== target.number) return false;
    return item.kind === 'settlement' ? item.record_id === target.recordId : contract.documents.includes(item.document_id);
  });
}
