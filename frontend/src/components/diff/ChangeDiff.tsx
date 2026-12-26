import ReactDiffViewer from 'react-diff-viewer-continued';
import { useId } from 'react';
import './diff.css';

export function ChangeDiff({ before, after, beforeTitle = '变更前', afterTitle = '变更后' }: {
  before: string; after: string; beforeTitle?: string; afterTitle?: string;
}) {
  const title = useId();
  if (before === after) return <p>所选内容一致。</p>;
  return <section className="history-diff" aria-labelledby={title} tabIndex={0}>
    <h3 id={title}>变更对比</h3>
    <ReactDiffViewer oldValue={before} newValue={after} leftTitle={beforeTitle} rightTitle={afterTitle}
      splitView={false} showDiffOnly={false} disableWorker />
  </section>;
}
