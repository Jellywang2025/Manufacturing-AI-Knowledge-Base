import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { FormDrawer } from '../../components/WorkbenchDrawer';
import { Button, Feedback, Field, ResourceState } from '../../components/Controls';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { activeAcl, GrantFields } from '../knowledge/library/AccessForm';
import { libraryPath, spacesPath, statusNames, type Acl, type FileStatus, type Space } from '../knowledge/library/api';
import { fdePaths, type ArchiveAttachment } from './api';

const initialAcl: Acl = { scope_type: 'UNSET', department_grants: [], user_grants: [], allow_download: false };

export function AttachmentTransferAction({ api, attachment, disabled }: {
  api: Api; attachment: ArchiveAttachment; disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState<number>();
  return <>
    {saved !== undefined ? <Link className="text-button" to={`${libraryPath}/${saved}`}>查看已转存资料</Link>
      : <Button disabled={disabled || attachment.deletion_pending} onClick={() => setOpen(true)}>转存企业空间</Button>}
    {open && <TransferForm api={api} attachment={attachment} onClose={() => setOpen(false)}
      onSaved={(id) => { setSaved(id); setOpen(false); }} />}
  </>;
}

function TransferForm({ api, attachment, onClose, onSaved }: {
  api: Api; attachment: ArchiveAttachment; onClose: () => void; onSaved: (id: number) => void;
}) {
  const [space, setSpace] = useState<number>();
  const [acl, setAcl] = useState(initialAcl);
  const spaces = useResource<Space[]>(api, spacesPath);
  const mutation = useMutation();
  const request = useRef<AbortController>(null);
  useEffect(() => () => request.current?.abort(), []);
  const canSubmit = space !== undefined && acl.scope_type !== 'UNSET' && !mutation.pending && (
    acl.scope_type === 'COMPANY'
    || ((acl.scope_type === 'DEPT' || acl.scope_type === 'COMBINED') && acl.department_grants.length > 0)
    || ((acl.scope_type === 'USER' || acl.scope_type === 'COMBINED') && acl.user_grants.length > 0)
  );

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit) return;
    const controller = new AbortController();
    const data = new FormData(event.currentTarget);
    request.current = controller;
    void mutation.run(async () => {
      const result = await api<{ id: number }>(`${fdePaths.attachments}/${attachment.id}/transfer`, {
        method: 'POST', signal: controller.signal, body: {
          ...activeAcl(acl), space_id: space, version: String(data.get('version') ?? '').trim() || null,
          status: data.get('status') as FileStatus,
        },
      });
      if (!controller.signal.aborted) onSaved(result.id);
    }, '附件已转存');
  }

  return <FormDrawer title="转存企业空间" onDismiss={mutation.pending ? undefined : onClose}>
    <p className="fde-filename">{attachment.filename}</p>
    <form className="form-stack" onSubmit={submit}>
      <ResourceState state={spaces}>{(items) => items.length ? <Field label="目标知识空间">
        <select value={space ?? ''} required disabled={mutation.pending} onChange={(event) => {
          setSpace(event.target.value ? Number(event.target.value) : undefined);
          setAcl(initialAcl);
        }}>
          <option value="">选择知识空间</option>
          {items.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </Field> : <p className="muted">暂无可转存的知识空间。</p>}</ResourceState>
      <fieldset className="form-stack transfer-file-settings" disabled={mutation.pending}>
        <div className="library-file-fields">
          <Field label="文件版本"><input name="version" maxLength={120} placeholder="留空表示版本不明" /></Field>
          <Field label="有效状态"><select name="status">
            {Object.entries(statusNames).map(([status, label]) => <option key={status} value={status}>{label}</option>)}
          </select></Field>
        </div>
        {space !== undefined && <GrantFields key={space} api={api} spaceId={space} acl={acl} setAcl={setAcl} requireScope />}
      </fieldset>
      <Feedback error={mutation.result.error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={mutation.pending} onClick={onClose}>取消</Button>
        <Button type="submit" variant="primary" disabled={!canSubmit}>
          {mutation.pending ? '正在转存…' : '确认转存'}
        </Button>
      </div>
    </form>
  </FormDrawer>;
}
