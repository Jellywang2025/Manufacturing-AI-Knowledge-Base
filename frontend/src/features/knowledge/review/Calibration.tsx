import { useEffect, useState } from 'react';
import { Progress, Tabs } from 'antd';
import { BusinessTable } from '../../../components/BusinessTable';
import { Button, Feedback, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { documentPath, type LibraryDocument, type LibraryTransfer } from '../library/api';
import { documentOperation, useDocumentAccessLoss } from '../library/access-loss';
import { OriginalPage } from './OriginalPage';
import type { CalibrationEntry, Evidence, EvidenceReference, SourceLine } from './api';

type PageTable = { rows: string[][]; cells?: { header: boolean; row_start: number }[] };
type Recognition = {
  status: 'QUEUED' | 'PROCESSING' | 'FAILED' | 'READY' | 'UNPROCESSED'; error?: string;
  current_page?: number; total_pages?: number; pages?: { page_no: number; lines: SourceLine[]; tables: PageTable[] }[];
};
const reviewStatus = { PENDING: '待核对', READY: '识别完成', CONFIRMED: '已核准' };

export function RecognitionStatus({ api, id, writable, page, onAccessLost }: {
  api: Api; id: number; writable: boolean; page?: number; onAccessLost?: (message: string) => void;
}) {
  const path = `${documentPath(id)}/recognition`;
  const [poll, setPoll] = useState(0);
  const action = useMutation();
  const state = useResource<Recognition>(api, path, poll + action.revision, true, true);
  useDocumentAccessLoss(state, onAccessLost);
  const snapshot = state.value;
  const busy = snapshot?.status === 'QUEUED' || snapshot?.status === 'PROCESSING';
  useEffect(() => {
    if (!busy || state.error) return;
    const timer = window.setTimeout(() => setPoll((value) => value + 1), 1500);
    return () => window.clearTimeout(timer);
  }, [busy, snapshot, state.error]);
  return <ResourceState state={state}>{(job) => <div className="review-recognition">
    <p role="status">{{ QUEUED: '等待文字识别', PROCESSING: '正在识别文字', FAILED: '文字识别未完成',
      READY: '文字识别已完成', UNPROCESSED: '尚未识别文字' }[job.status]}</p>
    {!!job.total_pages && <Progress
      percent={Math.round(Math.min(job.total_pages, job.current_page ?? 0) / job.total_pages * 100)}
      format={() => `第 ${job.current_page ?? 0} / 共 ${job.total_pages} 页`} />}
    {page !== undefined && <RecognitionPage job={job} page={page} />}
    {job.error && <Feedback error={job.error} />}
    <Feedback {...action.result} />
    {writable && !busy && <div className="library-actions">
      {job.status !== 'READY' && <Button disabled={action.pending} onClick={() => void action.run(async () => {
        await documentOperation(() => api(path, { method: 'POST', body: { force_ocr: false } }), onAccessLost);
      }, '已提交识别')}>识别资料</Button>}
      <Button disabled={action.pending} onClick={() => void action.run(async () => {
        await documentOperation(() => api(path, { method: 'POST', body: { force_ocr: true } }), onAccessLost);
      }, '已提交逐页重识')}>强制识别全部页面</Button>
    </div>}
  </div>}</ResourceState>;
}

function RecognitionPage({ job, page }: { job: Recognition; page: number }) {
  const value = job.pages?.find((item) => item.page_no === page);
  return <Tabs items={[
    { key: 'text', label: '识别全文', children: value?.lines.length ? <div className="review-page-text">
      {value.lines.map((line, index) => <p key={index}>{line.text}</p>)}
    </div> : <p className="muted">本页暂无识别文字。</p> },
    { key: 'tables', label: '结构化表格', children: value?.tables.length ? value.tables.map((table, index) =>
      <RecognizedTable key={`${page}-${index}`} table={table} id={`recognition-${page}-${index}`} />)
      : <p className="muted">本页暂无识别表格。</p> },
  ]} />;
}

function RecognizedTable({ table, id }: { table: PageTable; id: string }) {
  const columns = Math.max(0, ...table.rows.map((row) => row.length));
  const hasHeader = table.cells?.some((cell) => cell.header && cell.row_start === 0);
  return <BusinessTable<{ id: number; cells: string[] }> id={id} rowKey="id"
    rows={table.rows.slice(hasHeader ? 1 : 0).map((cells, position) => ({ id: position, cells }))}
    columns={Array.from({ length: columns }, (_, index) => ({
      title: (hasHeader && table.rows[0]?.[index]) || `第 ${index + 1} 列`, key: String(index),
      render: (_, row) => row.cells[index] ?? '',
    }))} />;
}

export function Calibration({ api, item, transfer, revision, onAccessLost }: {
  api: Api; item: LibraryDocument; transfer: LibraryTransfer; revision: number;
  onAccessLost: (message: string) => void;
}) {
  const [selected, setSelected] = useState<number>();
  const state = useResource<CalibrationEntry[]>(api, `${documentPath(item.id)}/calibration-logs`, revision);
  const reference = useResource<EvidenceReference>(api, selected === undefined ? null
    : `${documentPath(item.id)}/formal-evidence/${selected}`, revision);
  useDocumentAccessLoss(state, onAccessLost);
  useDocumentAccessLoss(reference, onAccessLost);
  return <section aria-label="校准日志" className="review-calibration">
    <h3>校准日志</h3>
    <ResourceState state={state}>{(entries) => entries.length ? <ol>
      {entries.map((entry) => <li key={entry.id}>
        <strong>{entry.label}</strong>
        <span>{entry.old_value ?? '待核对'} → {entry.new_value ?? '待核对'}</span>
        {entry.old_status !== entry.new_status && <span>状态 {entry.old_status ? reviewStatus[entry.old_status] : '未登记'}
          {' → '}{entry.new_status ? reviewStatus[entry.new_status] : '已撤回'}</span>}
        {entry.old_continuation_confirmed !== entry.new_continuation_confirmed &&
          <span>文字续接 {entry.old_continuation_confirmed ? '已确认' : '待核对'} → {entry.new_continuation_confirmed ? '已确认' : '待核对'}</span>}
        {entry.old_goods_owner !== entry.new_goods_owner &&
          <span>货物归属 {entry.old_goods_owner ?? '待核对'} → {entry.new_goods_owner ?? '待核对'}</span>}
        <span>{entry.actor_kind === 'SYSTEM' ? '系统重算' : entry.actor_name ?? `经办人 ${entry.actor_id}`}</span>
        <time dateTime={entry.created_at}>{new Date(entry.created_at).toLocaleString('zh-CN', { hour12: false })}</time>
        {entry.old_evidence_id && <Button onClick={() => setSelected(entry.old_evidence_id ?? undefined)}>查看原引用</Button>}
        {entry.new_evidence_id && <Button onClick={() => setSelected(entry.new_evidence_id ?? undefined)}>查看新证据</Button>}
      </li>)}
    </ol> : <p className="muted">暂无校准记录。</p>}</ResourceState>
    {!state.error && selected !== undefined && <ResourceState state={reference}>{(record) => <>
      <p>{record.label} <strong>{record.value}</strong>{record.corrected && ' · 已更正'}</p>
      {!record.corrected && record.eligible_for_formal === false && <p className="muted">该资料当前不供正式取材。</p>}
      {record.corrected && !record.replacement && <p className="library-warning">当前无有效取材值。</p>}
      {record.replacement && <Button onClick={() => setSelected(record.replacement?.id)}>
        查看当前依据 {record.replacement.value}
      </Button>}
      <OriginalPage key={record.id} documentId={item.id} filename={item.filename}
        initialPage={record.evidence[0]?.page_no ?? 1} transfer={transfer} evidence={record.evidence} context={[]} onAccessLost={onAccessLost} />
    </>}</ResourceState>}
  </section>;
}

export function CurrentEvidence({ api, item, revision, transfer, onAccessLost }: {
  api: Api; item: LibraryDocument; revision: number; transfer: LibraryTransfer;
  onAccessLost: (message: string) => void;
}) {
  const state = useResource<Evidence[]>(api, `${documentPath(item.id)}/formal-evidence`, revision);
  useDocumentAccessLoss(state, onAccessLost);
  const [selected, setSelected] = useState<number>();
  const record = state.error ? undefined : state.value?.find((entry) => entry.id === selected);
  return <section aria-label="有效证据" className="review-calibration">
    <h3>有效证据</h3>
    <ResourceState state={state}>{(entries) => entries.length ? <ul>{entries.map((entry) => <li key={entry.id}>
      <Button onClick={() => setSelected(entry.id)}>{entry.label}</Button> <strong>{entry.value}</strong>
    </li>)}</ul> : <p className="muted">当前无有效取材值。</p>}</ResourceState>
    {record && <OriginalPage key={record.id} documentId={item.id} filename={item.filename}
      initialPage={record.evidence[0]?.page_no ?? 1} transfer={transfer} evidence={record.evidence} context={[]} onAccessLost={onAccessLost} />}
  </section>;
}
