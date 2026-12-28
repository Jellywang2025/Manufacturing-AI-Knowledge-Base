import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { documentPath, spacesPath, type LibraryTransfer } from '../library/api';
import { documentOperation, isDocumentAccessDenied, useDocumentAccessLoss } from '../library/access-loss';
import { RecognitionStatus } from './Calibration';
import { OriginalPage } from './OriginalPage';
import type { Decision, ReviewItem, SourceLine } from './api';

function SourceList({ title, lines }: { title: string; lines: SourceLine[] }) {
  if (!lines.length) return null;
  return <section className="review-lines">
    <h4>{title}</h4>
    <ul>{lines.map((line, index) => <li key={index}><small>第 {line.page_no} 页</small>
      <span>{line.text}</span></li>)}</ul>
  </section>;
}

function ReviewPanel({ item, api, transfer, writable, busy, onSave, onStage, onAccessLost }: {
  item: ReviewItem; api: Api; transfer: LibraryTransfer; writable: boolean; busy: boolean;
  onSave: (decision: Decision) => void; onStage: (decision: Decision) => void;
  onAccessLost: (documentId: number, message: string) => void;
}) {
  const page = item.evidence[0]?.page_no ?? item.context[0]?.page_no ?? 1;
  const [currentPage, setCurrentPage] = useState(page);
  const [approvedPage, setApprovedPage] = useState<number>();
  const [value, setValue] = useState(item.value ?? '');
  const [connected, setConnected] = useState(item.continuation_confirmed === true);
  const [owner, setOwner] = useState(item.goods_owner ?? '');
  const [anchoring, setAnchoring] = useState(false);
  const [anchor, setAnchor] = useState<{ page_no: number; bbox: SourceLine['bbox'] }>();
  const [sourceText, setSourceText] = useState('');
  const [suggestions, setSuggestions] = useState<{ page: number; lines: string[] }>();
  const visual = useMutation();
  const activeItem = useRef(false);
  useLayoutEffect(() => {
    activeItem.current = true;
    return () => { activeItem.current = false; };
  }, []);
  const continuation = item.field.startsWith('parameter_continuation');
  const derived = (item.dependencies?.length ?? 0) > 0;
  const needsAnchor = item.requires_source ?? !item.evidence.length;
  const newSource = anchor && sourceText.trim() ? { ...anchor, text: sourceText.trim() } : undefined;
  const decisionAllowed = continuation ? connected && owner.trim() !== ''
    : value.trim() !== '' && (!needsAnchor || newSource !== undefined);
  const hidePage = useCallback(() => setApprovedPage(undefined), []);
  const accessLost = useCallback((message: string) => {
    if (activeItem.current) onAccessLost(item.document_id, message);
  }, [item.document_id, onAccessLost]);
  const pageVisible = approvedPage === currentPage;

  function makeDecision(action: Decision['action']): Decision {
    return {
      item_id: item.id, action, revision: item.revision,
      ...(action === 'CORRECT' && !continuation ? { value: value.trim() } : {}),
      ...(action === 'CORRECT' && newSource ? { source: newSource } : {}),
      ...(continuation ? { continuation_confirmed: connected, goods_owner: owner.trim() || null } : {}),
    };
  }

  return <div className="review-split">
    <div className="review-page-pane"><OriginalPage documentId={item.document_id} filename={item.filename} initialPage={page} transfer={transfer}
      evidence={anchor ? [{ ...anchor, text: sourceText }] : item.evidence}
      context={item.context} onPage={setCurrentPage}
      onLoading={hidePage} onLoaded={setApprovedPage} onAccessLost={accessLost}
      onAnchor={anchoring ? (page_no, bbox) => { setAnchor({ page_no, bbox }); setAnchoring(false); } : undefined} />
      <RecognitionStatus api={api} id={item.document_id} writable={writable && pageVisible}
        page={pageVisible ? currentPage : undefined} onAccessLost={accessLost} />
    </div>
    <section aria-label="字段核对" className="review-form" hidden={!pageVisible} aria-hidden={!pageVisible}>
      {pageVisible && <>
      <div className="review-field-heading"><h3>{item.label}</h3>
        <span className={item.status === 'PENDING' ? 'library-warning' : 'muted'}>{{
          PENDING: '待核对', READY: '已用于取材', CONFIRMED: '已核准',
        }[item.status]}</span>
      </div>
      <p>{item.reason}</p>
      {item.value !== null && <p>当前值 <strong>{item.value}</strong></p>}
      <SourceList title="字段原文" lines={item.evidence} />
      <SourceList title="前后文与表格线索" lines={item.context} />
      {continuation && item.goods_owner == null && !item.reason.includes('归属待核对') &&
        <p className="library-warning">货物归属待核对</p>}
      {writable && <>
        {continuation ? <>
          <label className="review-checkbox"><input type="checkbox" checked={connected}
            onChange={(event) => setConnected(event.target.checked)} />确认文字续接</label>
          <Field label="所属货物"><input value={owner} onChange={(event) => setOwner(event.target.value)}
            placeholder="填写原表序号与货物名称" maxLength={120} /></Field>
        </> : <Field label="核准值"><input value={value} maxLength={1024}
          onChange={(event) => setValue(event.target.value)}
          placeholder={['delivery_date', 'completion_deadline', 'actual_arrival_date'].includes(item.field) ? '年-月-日' : undefined} /></Field>}
        {derived && <p className="muted">请先核对计算所用字段。更正金额须与核准输入的计算结果一致。</p>}
        {!continuation && <>
          <div><Button onClick={() => setAnchoring(!anchoring)}>
            {anchoring ? '取消框选' : '框选字段原文'}
          </Button>{anchor && <span> 第 {anchor.page_no} 页已定位</span>}</div>
          {anchoring && <p className="muted">在原页拖动，框出字段所在区域。</p>}
          {anchor && <Field label="框内原文"><textarea value={sourceText} maxLength={8000}
            onChange={(event) => setSourceText(event.target.value)} /></Field>}
        </>}
        <div className="library-actions">
          <Button variant="primary" disabled={busy || !decisionAllowed || (!continuation && item.value !== value)}
            onClick={() => onSave(makeDecision('CONFIRM'))}>确认{continuation ? '续接及归属' : '当前值'}</Button>
          {!continuation && <Button disabled={busy || !decisionAllowed || (item.value === value.trim() && !newSource)}
            onClick={() => onSave(makeDecision('CORRECT'))}>保存更正</Button>}
          {!continuation && <Button disabled={busy || !decisionAllowed || (item.value === value.trim() && !newSource)}
            onClick={() => onStage(makeDecision('CORRECT'))}>加入本次更正</Button>}
          <Button disabled={busy} onClick={() => onSave(makeDecision('KEEP_PENDING'))}>保留待核对</Button>
        </div>
        {item.status === 'PENDING' && <div className="review-visual">
          <Button disabled={visual.pending} onClick={() => void visual.run(async () => {
            const result = await documentOperation(() => api<{ suggestions: { text: string }[] }>(`${documentPath(item.document_id)}/recognition/visual-review`, {
              method: 'POST', body: { page_no: currentPage, engine: 'LOCAL' },
            }), accessLost);
            if (activeItem.current) setSuggestions({ page: currentPage, lines: result.suggestions.map((hint) => hint.text) });
          }, '请与原件核对后填写核准值')}>获取本页视觉提示</Button>
          <Feedback {...visual.result} />
          {suggestions?.page === currentPage && (suggestions.lines.length
            ? <ul>{suggestions.lines.map((line, index) => <li key={index}>{line}</li>)}</ul>
            : <p className="muted">本页未返回文字提示。</p>)}
        </div>}
      </>}
      </>}
    </section>
  </div>;
}

export function ReviewWorkspace({ api, spaceId, transfer, documentId, revision, canReview, onClose }: {
  api: Api; spaceId: number; transfer: LibraryTransfer; documentId?: number;
  revision: number; canReview: boolean; onClose: () => void;
}) {
  const [selected, setSelected] = useState<ReviewItem>();
  const [staged, setStaged] = useState<{ item: ReviewItem; decision: Decision }[]>([]);
  const [reload, setReload] = useState(0);
  const [filter, setFilter] = useState('ALL');
  const [deniedDocuments, setDeniedDocuments] = useState<ReadonlySet<number>>(() => new Set());
  const [accessNotice, setAccessNotice] = useState<string>();
  const saved = useMutation();
  const refresh = revision + saved.revision + reload;
  const list = useResource<ReviewItem[]>(api, `${spacesPath}/${spaceId}/review-items`, refresh, true);
  const availableRows = list.error ? [] : list.value?.filter((row) => !deniedDocuments.has(row.document_id));
  const selectedLive = availableRows?.find((row) => row.id === selected?.id);
  const path = selectedLive ? `${documentPath(selectedLive.document_id)}/review-items/${selectedLive.id}` : null;
  const detail = useResource<ReviewItem>(api, path, refresh, true);
  const rows = availableRows?.filter((row) => (documentId === undefined || row.document_id === documentId) &&
    (filter === 'ALL' || row.status === filter));
  const stagedDocument = staged[0]?.item.document_id;
  const item = detail.error ? undefined : detail.value;
  const activeDocument = useRef<number | undefined>(undefined);
  const selectedDocument = selectedLive?.document_id;
  useLayoutEffect(() => {
    activeDocument.current = selectedDocument;
    return () => { activeDocument.current = undefined; };
  }, [selectedDocument]);
  const accessLost = useCallback((id: number, message: string) => {
    setDeniedDocuments((previous) => new Set([...previous, id]));
    setSelected((previous) => previous?.document_id === id ? undefined : previous);
    setStaged((entries) => entries.filter((entry) => entry.item.document_id !== id));
    if (activeDocument.current === id) setAccessNotice(message);
  }, []);
  const detailDenied = useCallback((message: string) => {
    if (selectedDocument !== undefined) accessLost(selectedDocument, message);
  }, [accessLost, selectedDocument]);
  const listDenied = useCallback(() => {
    setSelected(undefined);
    setStaged([]);
  }, []);
  useDocumentAccessLoss(detail, detailDenied);
  useDocumentAccessLoss(list, listDenied);

  function save(id: number, decisions: Decision[]) {
    void saved.run(async () => {
      try {
        await api(`${documentPath(id)}/review-decisions`, { method: 'POST', body: { items: decisions } });
      } catch (error) {
        if (error instanceof ApiError && isDocumentAccessDenied(error.status)) {
          accessLost(id, error.message);
        }
        if (error instanceof ApiError && error.status === 409) {
          setReload((value) => value + 1);
          setStaged((entries) => entries.filter((entry) => entry.item.document_id !== id));
        }
        throw error;
      }
      setStaged((entries) => entries.filter((entry) => !decisions.some((action) => action.item_id === entry.item.id)));
    }, '核对结果已保存');
  }

  return <section className="panel review-workspace" aria-label="资料复核清单">
    <div className="review-heading"><h2>复核清单</h2><Button onClick={onClose}>关闭复核</Button></div>
    <Field label="复核状态"><select value={filter} onChange={(event) => { setFilter(event.target.value); setSelected(undefined); }}>
      <option value="ALL">全部</option><option value="PENDING">待核对</option>
      <option value="READY">已用于取材</option><option value="CONFIRMED">已核准</option>
    </select></Field>
    <ResourceState state={list}>{() => rows?.length ? <ul className="review-list">
      {rows.map((row) => <li key={row.id}>
        <button type="button" aria-pressed={selected?.id === row.id} onClick={() => {
          setAccessNotice(undefined);
          setSelected(row);
        }}>
          <strong>{row.label}</strong><span>{row.kind === 'SAMPLE' ? '清晰抽查' : '待核对'}</span>
          {!documentId && <span>{row.filename}</span>}
          <small>{row.reason}</small>
          {(row.evidence[0] ?? row.context[0]) && <small>第 {(row.evidence[0] ?? row.context[0]).page_no} 页</small>}
        </button>
      </li>)}
    </ul> : <p className="muted">当前没有待核对字段或抽查样本。</p>}</ResourceState>
    {!isDocumentAccessDenied(list.errorStatus) && staged.length > 0 && <section className="review-batch" aria-label="本次更正">
      <ul>{staged.map(({ item: entry, decision }) => <li key={entry.id}>
        {entry.label} → {decision.value}
        <Button onClick={() => setStaged((values) => values.filter((value) => value.item.id !== entry.id))}>移除</Button>
      </li>)}</ul>
      <Button variant="primary" disabled={saved.pending}
        onClick={() => { if (stagedDocument) save(stagedDocument, staged.map((entry) => entry.decision)); }}>
        提交 {staged.length} 项更正
      </Button>
    </section>}
    <Feedback message={saved.result.message} error={accessNotice ?? saved.result.error} />
    {path && <ResourceState state={detail}>{(value) => <ReviewPanel key={value.id}
      api={api} item={value} transfer={transfer} writable={canReview && value.can_review !== false} busy={saved.pending}
      onAccessLost={accessLost}
      onSave={(decision) => save(value.document_id, [decision])}
      onStage={(decision) => setStaged((items) => [
        ...items.filter((entry) => entry.item.document_id === value.document_id && entry.item.id !== value.id),
        { item: value, decision },
      ])} />}</ResourceState>}
    {item && stagedDocument && stagedDocument !== item.document_id &&
      <p className="muted">本次更正适用于 {staged[0].item.filename}。</p>}
  </section>;
}
