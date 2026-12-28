import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Button, Feedback, Field } from '../../../components/Controls';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { useMutation } from '../../../lib/use-resource';
import { documentOperation } from './access-loss';
import { documentAccept, documentFileHint, statusNames, type FileStatus, type LibraryDocument, type VersionTransfer } from './api';

export function VersionForm({ item, replace, close, saved, onAccessLost }: {
  item: LibraryDocument; replace: VersionTransfer; close: () => void; saved: (id: number) => void;
  onAccessLost: (message: string) => void;
}) {
  const action = useMutation();
  const controller = useRef<AbortController>(null);
  const [validation, setValidation] = useState<string>();
  useEffect(() => () => controller.current?.abort(), []);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const file = values.get('file');
    if (!(file instanceof File) || !file.name) return;
    const version = String(values.get('version') ?? '').trim();
    if (!version || version === item.version) {
      setValidation('请填写不同的新版本号。');
      return;
    }
    const request = new AbortController();
    controller.current = request;
    void action.run(async () => {
      const replacement = await documentOperation(() => replace(
        item.id, file, { version, status: values.get('status') as FileStatus }, request.signal,
      ), onAccessLost);
      if (!request.signal.aborted) saved(replacement.id);
    }, '');
  }

  return <FormDrawer title="上传新版本" onDismiss={action.pending ? undefined : close}>
    <form className="form-stack" onSubmit={submit} onChange={() => setValidation(undefined)}>
      <p>新版本沿用当前资料的授权。</p>
      <Field label="选择新文件" hint={documentFileHint}><input name="file" type="file" accept={documentAccept} required /></Field>
      <Field label="新版本号"><input name="version" required maxLength={120} /></Field>
      <Field label="有效状态"><select name="status" defaultValue="DRAFT">
        {Object.entries(statusNames).map(([status, label]) => <option key={status} value={status}>{label}</option>)}
      </select></Field>
      <Feedback error={validation ?? action.result.error} />
      <div className="form-actions"><Button data-drawer-dismiss disabled={action.pending}>取消</Button>
        <Button type="submit" variant="primary" disabled={action.pending}>确认换版</Button></div>
    </form>
  </FormDrawer>;
}
