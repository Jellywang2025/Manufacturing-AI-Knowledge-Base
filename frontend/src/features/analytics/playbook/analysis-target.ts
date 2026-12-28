import { ApiError, type Api } from '../../../lib/api';
import { contractAnalysisReceiptPath, contractRecordsPath, type ContractEvidenceBinding, type ContractRecord } from '../../knowledge/contracts/api';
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

async function readAnalysisReceipt(record: ContractRecord, api: Api, signal: AbortSignal) {
  signal.throwIfAborted();
  let count = '';
  const records = await api<ContractRecord[]>(contractAnalysisReceiptPath(record.contract_no, record.id), {
    signal, headers: (headers) => { count = headers.get('X-Total-Count') ?? ''; },
  });
  signal.throwIfAborted();
  if (count !== '1' || !Array.isArray(records) || records.length !== 1) return undefined;
  const [current] = records;
  if (!current || current.id !== record.id || current.contract_no !== record.contract_no
    || String(current.source_batch_id) !== String(record.source_batch_id)
    || current.source_record_no !== record.source_record_no
    || contractSigningBusinessDay(current) !== contractSigningBusinessDay(record)) return undefined;
  const receipt = current.analysis_receipt;
  if (!receipt || !Number.isSafeInteger(receipt.mapping_version_id) || receipt.mapping_version_id <= 0
    || !Array.isArray(receipt.references)) return undefined;
  const ids = new Set<number>();
  const evidenceIds = new Set<number>();
  for (const reference of receipt.references) {
    if (!reference || !Number.isSafeInteger(reference.document_id) || reference.document_id <= 0
      || typeof reference.record_id !== 'string' || !reference.record_id
      || typeof reference.document_version !== 'string' || !reference.document_version
      || ids.has(reference.document_id)) return undefined;
    ids.add(reference.document_id);
    const bindings = reference.evidence_bindings;
    if (bindings === undefined) continue;
    if (!Array.isArray(bindings)) return undefined;
    for (const binding of bindings) {
      if (!isEvidenceBinding(binding) || evidenceIds.has(binding.evidence_id)) return undefined;
      evidenceIds.add(binding.evidence_id);
    }
  }
  return receipt;
}

function isEvidenceBinding(item: ContractEvidenceBinding | null | undefined): item is ContractEvidenceBinding {
  return Boolean(item && Number.isSafeInteger(item.evidence_id) && item.evidence_id > 0
    && typeof item.binding === 'string' && /^[0-9a-f]{64}$/u.test(item.binding));
}

function originalEvidenceBindings(result: AnalysisRun) {
  const bindings = new Map<number, string | null>();
  if (!Array.isArray(result.contract_evidence_basis)) return bindings;
  for (const item of result.contract_evidence_basis) {
    if (!item || !Number.isSafeInteger(item.evidence_id)) continue;
    const unique = !bindings.has(item.evidence_id) && isEvidenceBinding(item);
    bindings.set(item.evidence_id, unique ? item.binding : null);
  }
  const seen = new Set<number>();
  for (const item of result.evidence) {
    if (item.kind !== 'document') continue;
    if (seen.has(item.evidence_id)) bindings.set(item.evidence_id, null);
    seen.add(item.evidence_id);
  }
  return bindings;
}

function verifyContractSource(
  result: AnalysisRun, record: ContractRecord, records: Iterable<ContractRecord>, settlementIndex: number | undefined,
) {
  // 签约日未核实时，只有独立的原单关系或精确补录可确认记录身份。
  const signedDay = contractSigningBusinessDay(record);
  if (signedDay === undefined || (signedDay !== null && signedDay > result.business_date)) return undefined;
  const sameSource = (batch: number | string, number: string | null) =>
    Boolean(number && number === record.source_record_no && String(batch) === String(record.source_batch_id));
  if ([...records].filter((candidate) => sameSource(candidate.source_batch_id, candidate.source_record_no)).length > 1) {
    return undefined;
  }
  // 台账识别物理来源，分析依据把实际采用的原单绑定到事实行。
  const facts = new Set(result.evidence.flatMap((item) =>
    item.kind === 'raw' && item.label === '合同台账' && item.business_no === record.contract_no
      && item.fact_row_index != null && sameSource(item.batch_id, item.raw_doc_no)
      && result.rows[item.fact_row_index]?.number === record.contract_no ? [item.fact_row_index] : []));
  if (facts.size > 1) return undefined;
  const [sourceIndex] = facts;
  if (settlementIndex !== undefined && sourceIndex !== undefined && settlementIndex !== sourceIndex) return undefined;
  const index = sourceIndex ?? settlementIndex;
  return index === undefined ? undefined : { index, signingDatePending: signedDay === null };
}

function projectContractEvidence(result: AnalysisRun, number: string, readableEvidence: ReadonlySet<number>): AnalysisRun {
  const indices = new Map<number, number>();
  const evidence = result.evidence.filter((item, index) => {
    if (item.kind === 'document' && item.contract_no === number
      && !readableEvidence.has(item.evidence_id)) return false;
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

  const readableEvidence = new Set<number>();
  const deliver = (contract?: ContractFact) => ({ result: projectContractEvidence(result, target.number, readableEvidence), contract });

  try {
    const records = await readContractRecords(target.number, api, signal);
    signal.throwIfAborted();
    if (!records) return deliver();
    const record = records.get(target.recordId);
    if (record?.id !== target.recordId) return deliver();
    const receipt = await readAnalysisReceipt(record, api, signal);
    if (!receipt || receipt.mapping_version_id !== result.mapping_version_id) return deliver();
    const source = verifyContractSource(result, record, records.values(), settlementIndex);
    const references = new Map<number, { documentId: number; version: string; selected: boolean; binding: string }>();
    for (const reference of receipt.references) {
      const owner = records.get(reference.record_id);
      const selected = owner === record;
      // 只保留本次台账确认过且当前仍归属相同记录的原件。
      if (!owner || (selected && !source) || !owner.documents.some(({ id }) => id === reference.document_id)) continue;
      for (const item of reference.evidence_bindings ?? []) {
        references.set(item.evidence_id, {
          documentId: reference.document_id, version: reference.document_version, selected, binding: item.binding,
        });
      }
    }
    const originalBindings = originalEvidenceBindings(result);
    const documents = new Set<number>();
    for (const item of result.evidence) {
      if (item.kind !== 'document' || item.contract_no !== target.number) continue;
      const current = references.get(item.evidence_id);
      if (!current || current.documentId !== item.document_id || current.version !== item.document_version
        || current.binding !== originalBindings.get(item.evidence_id)) continue;
      readableEvidence.add(item.evidence_id);
      if (current.selected) documents.add(item.document_id);
    }
    return deliver(source && { ...source, documents: [...documents] });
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
