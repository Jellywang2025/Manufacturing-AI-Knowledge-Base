import { useEffect, useId, useRef, useState } from 'react';
import { Button, Feedback, ResourceState } from '../../../components/ui';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { controlledPreviewPage, documentPath, type LibraryTransfer } from '../library/api';
import type { EvidenceReference, SourceLine } from '../review/api';
import { OriginalPage } from '../review/OriginalPage';
import type { Citation } from './api';

export function Correction({ citation }: { citation: Citation }) {
  if (!citation.corrected) return null;
  const current = citation.replacement;
  if (!current) return <span className="knowledge-correction">已更正 · 当前依据暂不可用</span>;
  const value = current.excerpt || `当前值 ${current.value}`;
  return <span className="knowledge-correction tabular">已更正 · {value}</span>;
}

export function CitationDrawer({ api, citation, transfer, ready, onClose, onLoading, onLoaded, onAccessLost }: {
  api: Api; citation: Citation; transfer: LibraryTransfer; ready: boolean; onClose: () => void;
  onLoading: () => void; onLoaded: () => void; onAccessLost: (message: string) => void;
}) {
  const headingId = useId();
  const close = useRef<HTMLButtonElement>(null);
  const [showCurrent, setShowCurrent] = useState(false);
  const currentId = citation.replacement?.id;
  const page = controlledPreviewPage(citation.document_id, citation.preview_url);
  const evidence: SourceLine[] = citation.bbox
    ? [{ page_no: citation.page_no, bbox: citation.bbox, text: citation.excerpt }] : [];

  useEffect(() => {
    close.current?.focus({ preventScroll: true });
    if (window.matchMedia?.('(width < 1180px)').matches) close.current?.scrollIntoView?.({ block: 'nearest' });
  }, []);

  return <aside role="dialog" aria-labelledby={headingId} className="panel knowledge-drawer"
    onKeyDown={(event) => { if (event.key === 'Escape') onClose(); }}>
    <header className="knowledge-drawer-heading">
      <h2 id={headingId}>引用证据</h2>
      <Button ref={close} onClick={onClose} aria-label="关闭引用证据">关闭</Button>
    </header>
    {page !== undefined ? <>
      {ready && <div className="knowledge-source">
        <h3>{citation.filename}</h3>
        <Correction citation={citation} />
        {citation.excerpt && !showCurrent && <blockquote>{citation.excerpt}</blockquote>}
      </div>}
      {(showCurrent || (ready && citation.corrected && currentId !== undefined)) &&
        <Button className="knowledge-source-switch" aria-pressed={showCurrent} onClick={() => {
          onLoading();
          setShowCurrent(!showCurrent);
        }}>{showCurrent ? '查看历史依据' : '查看更正依据'}</Button>}
      {showCurrent && currentId === undefined && <p className="muted">当前无有效取材依据。</p>}
      {showCurrent && currentId !== undefined && <CurrentSource api={api} citation={citation}
        evidenceId={currentId} transfer={transfer} ready={ready}
        onLoading={onLoading} onLoaded={onLoaded} onAccessLost={onAccessLost} />}
      {!showCurrent && <OriginalPage documentId={citation.document_id} filename={ready ? citation.filename : '引用原件'}
        initialPage={page} transfer={transfer} evidence={ready ? evidence : []} context={[]}
        onLoading={onLoading} onLoaded={onLoaded} onAccessLost={onAccessLost} />}
    </> : <Feedback error="当前引用没有可打开的原页。" />}
  </aside>;
}

function CurrentSource({ api, citation, evidenceId, transfer, ready, onLoading, onLoaded, onAccessLost }: {
  api: Api; citation: Citation; evidenceId: number; transfer: LibraryTransfer;
  ready: boolean;
  onLoading: () => void; onLoaded: () => void;
  onAccessLost: (message: string) => void;
}) {
  const path = `${documentPath(citation.document_id)}/formal-evidence/${evidenceId}`;
  const current = useResource<EvidenceReference>(api, path);
  const record = current.value;
  const selected = record?.corrected ? record.replacement : record;
  const settledWithoutPage = record !== undefined && !selected?.evidence.length;
  useEffect(() => {
    if (current.error && [401, 403, 404].includes(current.errorStatus ?? 0)) onAccessLost(current.error);
  }, [current.error, current.errorStatus, onAccessLost]);
  useEffect(() => {
    if (settledWithoutPage) onLoaded();
  }, [settledWithoutPage, onLoaded]);
  return <section className="knowledge-current-source" aria-label="更正依据">
    <h3>更正依据</h3>
    <ResourceState state={current}>{() => {
      if (!selected) return <p className="muted">当前无有效取材依据。</p>;
      const evidence = selected.evidence;
      return evidence.length ? <OriginalPage key={selected.id} documentId={citation.document_id} filename={citation.filename}
        initialPage={evidence[0].page_no} transfer={transfer} evidence={ready ? evidence : []} context={[]}
        onLoading={onLoading} onLoaded={onLoaded} onAccessLost={onAccessLost} />
        : <p className="muted">当前依据暂无原文位置。</p>;
    }}</ResourceState>
  </section>;
}
