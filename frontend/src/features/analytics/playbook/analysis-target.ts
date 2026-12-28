import { ApiError, type Api } from '../../../lib/api';
import { contractQuery, contractRecordsPath, type ContractRecord } from '../../knowledge/contracts/api';
import { endpoints as mappings, type VersionSummary } from '../../ontology/mapping/types';
import type { AnalysisRun, Evidence, Snapshot } from './api';

export type AnalysisTarget = { kind: 'order'; number: string }
  | { kind: 'contract'; number: string; recordId: string | null };
export type ContractFact = { index: number; documents: number[]; signingDatePending?: boolean };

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

function isoWeekDate(year: string, week: number, weekday: number) {
  if (week < 1 || week > 53 || weekday < 1 || weekday > 7) return undefined;
  // ISO 第 1 周包含 1 月 4 日，周四所在年份决定第 53 周是否存在。
  const fourth = new Date(year + '-01-04T00:00:00Z');
  const monday = 4 - (fourth.getUTCDay() + 6) % 7 + (week - 1) * 7;
  const thursday = new Date(fourth);
  thursday.setUTCDate(monday + 3);
  if (thursday.getUTCFullYear() !== Number(year)) return undefined;
  fourth.setUTCDate(monday + weekday - 1);
  return fourth.getUTCFullYear() >= 1 && fourth.getUTCFullYear() <= 9999 ? fourth : undefined;
}

function signingBusinessDay(value: string) {
  const calendar = /^(\d{4})(-?)(\d{2})\2(\d{2})(?:[Tt ](.+))?$/u.exec(value.trim());
  const isoWeek = /^(\d{4})(-?)W(\d{2})(?:\2([1-7]))?(?:[Tt ](.+))?$/u.exec(value.trim());
  if (calendar?.[1] === '0000' || isoWeek?.[1] === '0000') return undefined;
  let midnight: Date;
  let timestamp: string | undefined;
  if (calendar) {
    const [, year, , month, date, time] = calendar;
    const day = [year, month, date].join('-');
    midnight = new Date(day + 'T00:00:00Z');
    if (!Number.isFinite(midnight.getTime()) || midnight.toISOString().slice(0, 10) !== day) return undefined;
    timestamp = time;
  } else if (isoWeek) {
    const [, year, , week, weekday = '1', time] = isoWeek;
    const date = isoWeekDate(year, Number(week), Number(weekday));
    if (!date) return undefined;
    midnight = date;
    timestamp = time;
  } else return undefined;
  const day = midnight.toISOString().slice(0, 10);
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

function contractSigningBusinessDay(record: ContractRecord) {
  if (!Object.hasOwn(record, 'signed_business_date')) {
    return record.signed_date == null ? null : signingBusinessDay(record.signed_date);
  }
  const day = record.signed_business_date;
  if (day === null) return null;
  return typeof day === 'string' && day.length === 10 && signingBusinessDay(day) === day ? day : undefined;
}

export function matchingFacts(result: Snapshot, target: AnalysisTarget) {
  return result.rows.flatMap((row, index) => {
    if (row.number !== target.number) return [];
    if (target.kind === 'order' && !row.category.split(' · ').every((category) => orderCategories.has(category))) return [];
    return [{ row, index }];
  });
}

async function readContractRecords(number: string, api: Api, signal: AbortSignal) {
  const pageSize = 200;
  const path = `${contractRecordsPath(number)}&limit=${pageSize}`;
  const records = new Map<string, ContractRecord>();
  let total: number | undefined;
  for (let offset = 0; total === undefined || offset < total; offset += pageSize) {
    signal.throwIfAborted();
    let countHeader = '';
    const page = await api<ContractRecord[]>(offset ? `${path}&offset=${offset}` : path, {
      signal, headers: (headers) => { countHeader = headers.get('X-Total-Count') ?? ''; },
    });
    signal.throwIfAborted();
    const count = Number(countHeader);
    if (!/^\d+$/u.test(countHeader) || !Number.isSafeInteger(count) || (total !== undefined && count !== total)
      || page.length !== Math.min(pageSize, count - offset)) return undefined;
    for (const record of page) {
      const id = String(record.id);
      if (record.contract_no !== number || records.has(id)) return undefined;
      records.set(id, record);
    }
    total = count;
  }
  return records;
}

async function readExactContract(record: ContractRecord, api: Api, signal: AbortSignal) {
  try {
    signal.throwIfAborted();
    let count = '';
    const records = await api<ContractRecord[]>('/knowledge/contracts?' + contractQuery(record.contract_no, record.id), {
      signal, headers: (headers) => { count = headers.get('X-Total-Count') ?? ''; },
    });
    signal.throwIfAborted();
    if (count !== '1' || records.length !== 1) return undefined;
    const [current] = records;
    if (current.id === record.id && current.contract_no === record.contract_no
      && String(current.source_batch_id) === String(record.source_batch_id)
      && current.source_record_no === record.source_record_no
      && contractSigningBusinessDay(current) === contractSigningBusinessDay(record)) return current;
  } catch (error) {
    signal.throwIfAborted();
    if (error instanceof ApiError && error.status === 401) throw error;
  }
  return undefined;
}

async function verifyContractSource(
  result: AnalysisRun, record: ContractRecord, records: Iterable<ContractRecord>, settlementIndex: number | undefined,
  api: Api, signal: AbortSignal,
) {
  // 签约日未核实时，只有独立的原单关系或精确补录可确认记录身份。
  const signedDay = contractSigningBusinessDay(record);
  if (signedDay === undefined || (signedDay !== null && signedDay > result.business_date)) return undefined;
  const sameSource = (batch: number | string, number: string | null) =>
    Boolean(number && number === record.source_record_no && String(batch) === String(record.source_batch_id));
  if ([...records].filter((candidate) => sameSource(candidate.source_batch_id, candidate.source_record_no)).length > 1) {
    return undefined;
  }
  const [mapping] = await api<VersionSummary[]>(mappings + '/versions?limit=1', { signal });
  signal.throwIfAborted();
  const sameMapping = mapping?.id === result.mapping_version_id;
  let index = settlementIndex;
  if (sameMapping) {
    // 台账识别物理来源，分析依据把实际采用的原单绑定到事实行。
    const facts = new Set(result.evidence.flatMap((item) =>
      item.kind === 'raw' && item.label === '合同台账' && item.business_no === record.contract_no
        && item.fact_row_index != null && sameSource(item.batch_id, item.raw_doc_no)
        && result.rows[item.fact_row_index]?.number === record.contract_no ? [item.fact_row_index] : []));
    if (facts.size > 1) return undefined;
    const [sourceIndex] = facts;
    if (settlementIndex !== undefined && sourceIndex !== undefined && settlementIndex !== sourceIndex) return undefined;
    index = sourceIndex ?? settlementIndex;
  }
  return index === undefined ? undefined : { index, signingDatePending: signedDay === null, sameMapping };
}

function projectContractEvidence(result: AnalysisRun, number: string, documents: ReadonlySet<number>): AnalysisRun {
  const indices = new Map<number, number>();
  const evidence = result.evidence.filter((item, index) => {
    if (item.kind === 'document' && item.contract_no === number && !documents.has(item.document_id)) return false;
    indices.set(index, indices.size);
    return true;
  });
  if (evidence.length === result.evidence.length) return result;
  const attribution = result.attribution;
  return { ...result, evidence, attribution: attribution && { ...attribution,
    evidence_indices: attribution.evidence_indices.flatMap((index) => {
      const visible = indices.get(index);
      return visible === undefined ? [] : [visible];
    }),
  } };
}

export async function verifyContractAnalysis(
  result: AnalysisRun, target: Extract<AnalysisTarget, { kind: 'contract' }>,
  api: Api, mayReadLedger: boolean, signal: AbortSignal,
): Promise<{ result: AnalysisRun; contract?: ContractFact }> {
  if (!target.recordId || result.scene !== 'receivables') return { result };
  const matches = matchingFacts(result, target);
  if (!matches.length) return { result };
  const settlementIndex = matches.length === 1 && result.evidence.some((item) =>
    item.kind === 'settlement' && item.contract_no === target.number && item.record_id === target.recordId)
    ? matches[0].index : undefined;
  if (!mayReadLedger) return { result, contract: settlementIndex === undefined ? undefined : { index: settlementIndex, documents: [] } };

  const readableDocuments = new Set<number>();
  const deliver = (contract?: ContractFact) => ({ result: projectContractEvidence(result, target.number, readableDocuments), contract });

  try {
    const records = await readContractRecords(target.number, api, signal);
    signal.throwIfAborted();
    if (!records) return deliver();
    const record = records.get(target.recordId);
    const source = record?.id === target.recordId
      ? await verifyContractSource(result, record, records.values(), settlementIndex, api, signal) : undefined;
    const citedDocuments = new Set(result.evidence.flatMap((item) =>
      item.kind === 'document' && item.contract_no === target.number ? [item.document_id] : []));
    for (const candidate of records.values()) {
      // 只重读快照实际引用的同号记录，最后再复核所选合同。
      if (candidate === record || !candidate.documents.some(({ id }) => citedDocuments.has(id))) continue;
      const current = await readExactContract(candidate, api, signal);
      for (const { id } of current?.documents ?? []) readableDocuments.add(id);
    }
    if (!record || !source) return deliver();
    const current = await readExactContract(record, api, signal);
    if (!current) return deliver();
    const documents = source.sameMapping ? current.documents.map(({ id }) => id) : [];
    for (const id of documents) readableDocuments.add(id);
    return deliver({ index: source.index, documents, signingDatePending: source.signingDatePending });
  } catch (error) {
    signal.throwIfAborted();
    if (error instanceof ApiError && error.status === 401) throw error;
    return deliver();
  }
}

export function relatedFactEvidence(result: Snapshot, target: AnalysisTarget, index: number, contract?: ContractFact): Evidence[] {
  return result.evidence.filter((item) => {
    if (item.kind === 'raw') return item.fact_row_index === index;
    if (target.kind !== 'contract' || contract?.index !== index || item.contract_no !== target.number) return false;
    return item.kind === 'settlement' ? item.record_id === target.recordId : contract.documents.includes(item.document_id);
  });
}
