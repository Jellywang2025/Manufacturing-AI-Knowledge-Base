import { Download, Paperclip } from 'lucide-react';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Button, Feedback } from '../../components/Controls';
import { useMutation } from '../../lib/use-resource';
import { type ArchiveAttachment, type ArchiveNote, type AttachmentTransfer } from './api';
import { Timestamp } from './shared';

export function NoteTimeline({ notes, acrossItems = false, actions }: {
  notes: ArchiveNote[]; acrossItems?: boolean; actions?: (note: ArchiveNote) => ReactNode;
}) {
  if (!notes.length) return <p className="muted">还没有过程备注。</p>;
  return <ol className="fde-timeline">
    {notes.map((note) => <li key={note.id}>
      {acrossItems && <h3>{note.item_title}</h3>}
      <div className="fde-meta">
        <span>{note.author_name ?? (note.created_by == null ? '未知记录人' : `用户 ${note.created_by}`)}</span>
        <Timestamp value={note.created_at} />
        {note.updated_at && <span>已编辑 <Timestamp value={note.updated_at} /></span>}
      </div>
      <p className="fde-prose">{note.content}</p>
      {actions?.(note)}
    </li>)}
  </ol>;
}

const sizeFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });

function fileSize(bytes: number) {
  if (bytes >= 1024 * 1024) return `${sizeFormat.format(bytes / (1024 * 1024))} MiB`;
  if (bytes >= 1024) return `${sizeFormat.format(bytes / 1024)} KiB`;
  return `${bytes} B`;
}

export function AttachmentList({ attachments, transfer, acrossItems = false, actions, disabled }: {
  attachments: ArchiveAttachment[]; transfer: AttachmentTransfer; acrossItems?: boolean;
  actions?: (attachment: ArchiveAttachment) => ReactNode; disabled?: boolean;
}) {
  const [downloading, setDownloading] = useState<number>();
  const mutation = useMutation();
  const activeDownload = useRef<AbortController>(null);
  useEffect(() => () => activeDownload.current?.abort(), []);

  async function download(attachment: ArchiveAttachment) {
    const controller = new AbortController();
    activeDownload.current = controller;
    setDownloading(attachment.id);
    await mutation.run(() => transfer.download(attachment, controller.signal), '');
    activeDownload.current = null;
    setDownloading(undefined);
  }

  if (!attachments.length) return <p className="muted">还没有过程附件。</p>;
  return <>
    <ul className="fde-files">
      {attachments.map((attachment) => <li key={attachment.id}>
        <Paperclip size={15} aria-hidden="true" />
        <div className="fde-file-details">
          {acrossItems && <h3>{attachment.item_title}</h3>}
          <p className="fde-filename">{attachment.filename}</p>
          <div className="fde-meta">
            <span className="tabular">{fileSize(attachment.size_bytes)}</span>
            <Timestamp value={attachment.created_at} />
            {attachment.deletion_pending && <span className="fde-warn">待完成删除</span>}
          </div>
          <div className="fde-actions">
            <Button disabled={disabled || mutation.pending || attachment.deletion_pending}
              aria-label={`下载 ${attachment.filename}`} onClick={() => void download(attachment)}>
              <Download size={14} aria-hidden="true" />{downloading === attachment.id ? '下载中…' : '下载'}
            </Button>
            {actions?.(attachment)}
          </div>
        </div>
      </li>)}
    </ul>
    <Feedback error={mutation.result.error} />
  </>;
}
