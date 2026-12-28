import { useLayoutEffect, useMemo, useRef, useState, type PointerEvent } from 'react';
import { Button, Feedback } from '../../../components/Controls';
import { ApiError, errorMessage } from '../../../lib/api';
import type { LibraryTransfer } from '../library/api';
import type { SourceLine } from './api';
import './review.css';

export function OriginalPage({ documentId, filename, initialPage, transfer, evidence, context, onPage, onAnchor,
  onLoading, onLoaded, onAccessLost }: {
  documentId: number; filename: string; initialPage: number; transfer: LibraryTransfer;
  evidence: SourceLine[]; context: SourceLine[]; onPage?: (page: number) => void;
  onAnchor?: (page: number, box: SourceLine['bbox']) => void;
  onLoading?: () => void; onLoaded?: (page: number) => void; onAccessLost?: (message: string) => void;
}) {
  const [page, setPage] = useState(initialPage);
  const [zoom, setZoom] = useState(100);
  const [retry, setRetry] = useState(0);
  const [selection, setSelection] = useState<SourceLine['bbox']>();
  const start = useRef<[number, number] | null>(null);
  const request = useMemo(() => ({ documentId, page, retry, transfer }), [documentId, page, retry, transfer]);
  const callbacks = useRef({ onLoaded, onAccessLost });
  const [image, setImage] = useState<{
    request: typeof request; url?: string; pages?: number; error?: string;
    bounds?: [number, number, number, number];
  }>();
  useLayoutEffect(() => { callbacks.current = { onLoaded, onAccessLost }; }, [onLoaded, onAccessLost]);
  useLayoutEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    request.transfer.preview(request.documentId, request.page, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(result.blob);
      setImage({ request, url, pages: result.pages, bounds: result.bounds });
      callbacks.current.onLoaded?.(request.page);
    }, (error: unknown) => {
      if (controller.signal.aborted) return;
      const message = errorMessage(error);
      setImage({ request, error: message });
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) callbacks.current.onAccessLost?.(message);
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [request]);
  const visible = image?.request === request ? image : undefined;
  const boxes = [
    ...evidence.filter((line) => line.page_no === page).map((line) => ({ line, context: false })),
    ...context.filter((line) => line.page_no === page).map((line) => ({ line, context: true })),
  ];
  function changePage(value: number) {
    onLoading?.();
    setSelection(undefined);
    setPage(value);
    onPage?.(value);
  }
  function point(event: PointerEvent<HTMLDivElement>): [number, number] {
    const rect = event.currentTarget.getBoundingClientRect();
    const [left, top, width, height] = visible?.bounds ?? [0, 0, 1, 1];
    return [
      Math.min(1, Math.max(0, ((event.clientX - rect.x) / rect.width - left) / width)),
      Math.min(1, Math.max(0, ((event.clientY - rect.y) / rect.height - top) / height)),
    ];
  }

  function region(event: PointerEvent<HTMLDivElement>): SourceLine['bbox'] | undefined {
    if (!start.current) return undefined;
    const [x1, y1] = start.current;
    const [x2, y2] = point(event);
    return [Math.min(x1, x2), Math.min(y1, y2), Math.max(x1, x2), Math.max(y1, y2)];
  }

  function position(bounds: SourceLine['bbox']) {
    const [x1, y1, x2, y2] = bounds;
    const [left, top, width, height] = visible?.bounds ?? [0, 0, 1, 1];
    return { left: `${(left + x1 * width) * 100}%`, top: `${(top + y1 * height) * 100}%`,
      width: `${(x2 - x1) * width * 100}%`, height: `${(y2 - y1) * height * 100}%` };
  }

  return <section className="review-original" aria-label="整页原件">
    <div className="review-page-tools">
      <Button disabled={page <= 1 || !visible?.url} onClick={() => changePage(page - 1)}>上一页</Button>
      <span>第 {page}{visible?.pages ? ` / ${visible.pages}` : ''} 页</span>
      <Button disabled={!visible?.url || page >= (visible?.pages ?? page)} onClick={() => changePage(page + 1)}>下一页</Button>
      <span className="review-spacer" />
      <Button aria-label="缩小" disabled={zoom <= 70} onClick={() => setZoom((value) => value - 30)}>−</Button>
      <span aria-label="缩放比例">{zoom}%</span>
      <Button aria-label="放大" disabled={zoom >= 250} onClick={() => setZoom((value) => value + 30)}>＋</Button>
    </div>
    <div className="review-page-scroll">
      {visible?.error && <div><Feedback error={visible.error} />
        <Button onClick={() => { onLoading?.(); setRetry((value) => value + 1); }}>重新加载原页</Button></div>}
      {!visible && <p role="status" className="muted">正在加载第 {page} 页…</p>}
      {visible?.url && <div className={onAnchor ? 'review-page-image selecting' : 'review-page-image'}
        style={{ width: `${zoom}%` }}
        onPointerDown={onAnchor ? (event) => {
          if (event.button !== 0) return;
          start.current = point(event);
          event.currentTarget.setPointerCapture?.(event.pointerId);
        } : undefined}
        onPointerMove={onAnchor ? (event) => { if (start.current) setSelection(region(event)); } : undefined}
        onPointerCancel={() => { start.current = null; setSelection(undefined); }}
        onPointerUp={onAnchor ? (event) => {
          const box = region(event);
          start.current = null;
          setSelection(undefined);
          if (box && box[2] - box[0] > .005 && box[3] - box[1] > .005) onAnchor(page, box);
        } : undefined}>
        <img src={visible.url} alt={`${filename}，第 ${page} 页`} draggable={false} />
        {onAnchor && selection && <span className="review-box nearby" aria-label="正在框选" style={position(selection)} />}
        {boxes.map(({ line, context: nearby }, index) => <span aria-label={nearby && boxes.some((box) => !box.context) ? '上下文高亮'
            : index === 0 ? '原文高亮' : '原文位置'} key={index}
          className={nearby ? 'review-box nearby' : 'review-box'}
          style={position(line.bbox)} />)}
      </div>}
    </div>
  </section>;
}
