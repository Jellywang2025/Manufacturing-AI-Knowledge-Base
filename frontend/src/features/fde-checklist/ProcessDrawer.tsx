import { X } from 'lucide-react';
import { useImperativeHandle, useRef, useState, type Ref } from 'react';
import { FormDrawer, useDiscardChanges, WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../components/Controls';
import type { Api } from '../../lib/api';
import { useMutation } from '../../lib/use-resource';
import { useWorkbenchLeaveGuard } from '../../lib/workbench-navigation';
import {
  fdePaths, maxAttachmentMiB, type ArchiveAttachment, type ArchiveNote, type AttachmentTransfer,
  type ChecklistItem, useFdeResource,
} from './api';
import { AttachmentList, NoteTimeline } from './ArchiveRecords';
import { ArchiveBoundary, ConfirmDelete, FdeResourceState, ToolLink } from './shared';
import { AttachmentTransferAction } from './TransferAttachment';

type RecordToDelete = { kind: 'note'; value: ArchiveNote } | { kind: 'attachment'; value: ArchiveAttachment };
export type ProcessDrawerHandle = { requestClose: (action: () => void) => void };

export function ProcessDrawer({ drawerId, item, api, transfer, onClose, onChange, ref }: {
  drawerId: string; item: ChecklistItem; api: Api; transfer: AttachmentTransfer;
  onClose: () => void; onChange: () => void; ref: Ref<ProcessDrawerHandle>;
}) {
  const [revision, setRevision] = useState(0);
  const [draft, setDraft] = useState('');
  const [editing, setEditing] = useState<ArchiveNote>();
  const [deleting, setDeleting] = useState<RecordToDelete>();
  const heading = useRef<HTMLHeadingElement>(null);
  const changes = useMutation();
  const discard = useDiscardChanges();
  const itemPath = `${fdePaths.items}/${item.id}`;
  const notes = useFdeResource<ArchiveNote[]>(api, `${itemPath}/notes`, revision);
  const attachments = useFdeResource<ArchiveAttachment[]>(api, `${itemPath}/attachments`, revision);
  const canChange = !changes.pending && !item.deletion_pending;

  const blocked = changes.pending || Boolean(editing || deleting);
  function requestClose(action: () => void, stay?: () => void) {
    if (blocked) stay?.();
    else discard(draft.length > 0, action, stay);
  }
  useWorkbenchLeaveGuard(blocked || draft.length > 0, requestClose);
  useImperativeHandle(ref, () => ({ requestClose }));
  const dismiss = blocked ? undefined : () => requestClose(onClose);

  function refresh() {
    setRevision((value) => value + 1);
  }

  function refreshRecords() {
    refresh();
    onChange();
  }

  function addNote(content: string) {
    void changes.run(async () => {
      await api(`${itemPath}/notes`, { method: 'POST', body: { content } });
      setDraft('');
      refreshRecords();
    }, '已添加备注');
  }

  async function updateNote(note: ArchiveNote, content: string) {
    await api(`${fdePaths.notes}/${note.id}`, { method: 'PATCH', body: { content } });
    setEditing(undefined);
    refreshRecords();
  }

  async function removeRecord(record: RecordToDelete) {
    const base = record.kind === 'note' ? fdePaths.notes : fdePaths.attachments;
    try {
      await api(`${base}/${record.value.id}`, { method: 'DELETE' });
      setDeleting(undefined);
    } finally {
      refreshRecords();
    }
  }

  function focusHeading(open: boolean) {
    if (!open) return;
    if (window.matchMedia?.('(width < 1180px)').matches) {
      heading.current?.scrollIntoView?.({ block: 'nearest' });
    }
    heading.current?.focus({ preventScroll: true });
  }

  return <WorkbenchDrawer title="核对项留痕" inline hideClose autoFocus={false} onDismiss={dismiss} afterOpenChange={focusHeading}>
    <div id={drawerId}>
    <ArchiveBoundary />
    <div className="fde-drawer-heading">
      <h2 ref={heading} tabIndex={-1}>{item.title}</h2>
      <Button aria-label="关闭留痕" disabled={blocked} onClick={dismiss}><X size={16} aria-hidden="true" /></Button>
    </div>
    <div className="fde-drawer-body">
      <section className="fde-guide">
        <h3>操作指引与沟通话术</h3>
        {item.guide ? <p className="fde-prose">{item.guide}</p> : <p className="muted">此核对项还没有操作指引。</p>}
        <ToolLink path={item.tool_path} />
      </section>
      <section className="fde-notes" aria-label="过程备注">
        <h3>过程备注</h3>
        {!item.deletion_pending && <form className="fde-note-form" onSubmit={(event) => {
          event.preventDefault();
          if (canChange && draft.trim()) addNote(draft.trim());
        }}>
          <Field label="添加过程备注">
            <textarea value={draft} onChange={(event) => setDraft(event.target.value)} maxLength={16000}
              placeholder="记录访谈要点、经办人反馈或待确认事项" rows={3} required />
          </Field>
          <div className="fde-actions"><Button type="submit" disabled={!canChange || !draft.trim()}>添加备注</Button></div>
        </form>}
        <FdeResourceState data={notes} retry={refresh}>
          {(records) => <NoteTimeline notes={records} actions={(note) => !item.deletion_pending && <div className="fde-actions">
            <Button disabled={!canChange} onClick={() => setEditing(note)}>编辑备注</Button>
            <Button disabled={!canChange} onClick={() => setDeleting({ kind: 'note', value: note })}>删除备注</Button>
          </div>} />}
        </FdeResourceState>
      </section>
      <section className="fde-attachments" aria-label="过程附件">
        <h3>过程附件</h3>
        {!item.deletion_pending && <Field label="上传附件" hint={`单份文件上限 ${maxAttachmentMiB} MiB`}>
          <input type="file" disabled={!canChange} onChange={(event) => {
            const input = event.currentTarget;
            const file = input.files?.[0];
            input.value = '';
            if (file && canChange) void changes.run(async () => {
              await transfer.upload(item.id, file);
              refreshRecords();
            }, '已上传附件');
          }} />
        </Field>}
        <FdeResourceState data={attachments} retry={refresh}>
          {(records) => <AttachmentList attachments={records} transfer={transfer} disabled={changes.pending}
            actions={(attachment) => !item.deletion_pending && <>
              <AttachmentTransferAction api={api} attachment={attachment} disabled={!canChange} />
              <Button disabled={!canChange}
                onClick={() => setDeleting({ kind: 'attachment', value: attachment })}>
                {attachment.deletion_pending ? '重试删除' : '删除附件'}
              </Button>
            </>} />}
        </FdeResourceState>
      </section>
      {!editing && !deleting && <Feedback {...changes.result} />}
    </div>
    {editing && <EditNote note={editing}
      onClose={() => setEditing(undefined)} onSave={(content) => updateNote(editing, content)} />}
    {deleting && <ConfirmDelete title={deleting.kind === 'note' ? '删除过程备注' : '删除过程附件'}
      onCancel={() => setDeleting(undefined)} onConfirm={() => removeRecord(deleting)}>
      {deleting.kind === 'note' ? '确认删除这条过程备注？' : `确认删除「${deleting.value.filename}」？`}
    </ConfirmDelete>}
    </div>
  </WorkbenchDrawer>;
}

function EditNote({ note, onClose, onSave }: {
  note: ArchiveNote; onClose: () => void; onSave: (content: string) => Promise<void>;
}) {
  const [content, setContent] = useState(note.content);
  const { pending, result, run } = useMutation();
  return <FormDrawer title="编辑过程备注" onDismiss={pending ? undefined : onClose}>
    <form className="form-stack" onSubmit={(event) => {
      event.preventDefault();
      if (!pending && content.trim()) void run(() => onSave(content.trim()), '');
    }}>
      <Field label="备注内容"><textarea rows={5} value={content} maxLength={16000} required
        onChange={(event) => setContent(event.target.value)} /></Field>
      <Feedback error={result.error} />
      <div className="form-actions">
        <Button data-drawer-dismiss onClick={onClose} disabled={pending}>取消</Button>
        <Button type="submit" className="fde-primary" disabled={pending || !content.trim()}>保存备注</Button>
      </div>
    </form>
  </FormDrawer>;
}
