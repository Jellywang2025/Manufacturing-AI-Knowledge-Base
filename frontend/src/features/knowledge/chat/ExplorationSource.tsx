import { useState, type ReactNode } from 'react';
import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import type { LibraryTransfer } from '../library/api';
import { OriginalPage } from '../review/OriginalPage';
import type { Evidence } from './exploration-api';

export function EvidenceText({ item }: { item: Evidence }) {
  return <>
    <p>{item.filename}{item.page_no ? ` · 第 ${item.page_no} 页` : ''}
      {item.document_version && ` · 版本 ${item.document_version}`}</p>
    {item.excerpt && <blockquote className="exploration-excerpt">{item.excerpt}</blockquote>}
    {item.context && <section aria-label="原文上下文">
      <h4>原文上下文</h4>
      <p style={{ whiteSpace: 'pre-wrap' }}>{item.context}</p>
    </section>}
  </>;
}

export function ExplorationSource({ item, transfer, close, accessLost, error }: {
  item: Evidence; transfer: LibraryTransfer; close: () => void;
  accessLost: (message: string) => void; error: ReactNode;
}) {
  const [ready, setReady] = useState(false);
  const { document_id: documentId, page_no: page } = item;
  if (!documentId || !page) return null;

  return <WorkbenchDrawer title="引用原文" size="compare" onDismiss={close}>
    {error}
    {ready && <>
      {item.source === 'document' && item.read_only === true && <p>原文只读，请对照原页、上下文及更正记录人工核对。</p>}
      <EvidenceText item={item} />
    </>}
    <OriginalPage documentId={documentId} filename={item.filename ?? '原件'} initialPage={page} transfer={transfer}
      evidence={item.bbox ? [{ page_no: page, bbox: item.bbox, text: item.excerpt ?? '' }] : []}
      context={[]} onLoading={() => setReady(false)} onLoaded={(shownPage) => setReady(shownPage === page)}
      onAccessLost={accessLost} />
  </WorkbenchDrawer>;
}
