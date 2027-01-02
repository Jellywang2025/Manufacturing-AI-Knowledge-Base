import { Checkbox, Radio } from 'antd';
import { useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { Button, Feedback, ResourceState } from '../../../components/Controls';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { OriginalPage } from '../review/OriginalPage';
import { isDocumentAccessDenied, useDocumentAccessLoss } from './access-loss';
import { documentPath, type LibraryDocument, type LibraryTransfer } from './api';

type Purpose = 'general' | 'contract';

export function DocumentPurposeForm({ api, item, version, transfer, close, saved, onAccessLost }: {
  api: Api; item: LibraryDocument; version: string; transfer: LibraryTransfer; close: () => void;
  saved: () => void; onAccessLost: (message: string) => void;
}) {
  const [purpose, setPurpose] = useState<Purpose>();
  const [reviewed, setReviewed] = useState(false);
  const [previewReady, setPreviewReady] = useState(false);
  const [revision, setRevision] = useState(0);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const controller = useRef<AbortController>(null);
  const path = documentPath(item.id);
  const recognition = useResource<{ status: string }>(api, `${path}/recognition`, revision);
  useDocumentAccessLoss(recognition, onAccessLost);
  useLayoutEffect(() => () => controller.current?.abort(), []);

  const canReview = recognition.value?.status === 'READY' && !recognition.error && previewReady && Boolean(purpose);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!purpose || !reviewed || !canReview || controller.current) return;
    const request = new AbortController();
    controller.current = request;
    setPending(true);
    setError('');
    try {
      await api<void>(`${path}/purpose`, {
        method: 'PUT', signal: request.signal, body: { purpose, version, reviewed: true },
      });
      if (!request.signal.aborted) saved();
    } catch (cause) {
      if (request.signal.aborted) return;
      if (cause instanceof ApiError && isDocumentAccessDenied(cause.status)) {
        onAccessLost(errorMessage(cause));
      } else {
        setReviewed(false);
        setError(errorMessage(cause));
      }
    } finally {
      if (!request.signal.aborted) {
        controller.current = null;
        setPending(false);
      }
    }
  }

  return <FormDrawer title="资料用途核验" size="compare" dirty={Boolean(purpose)} onDismiss={pending ? undefined : close}>
    <h3>{item.filename}</h3>
    <p>文件版本 {version}</p>
    <p>请核对当前版本原页并登记整份资料的用途。凭证归属请根据原文人工核对。</p>
    <ResourceState state={recognition}>{(record) => record.status === 'READY' ? null
      : <p>请先在资料详情完成「文字识别」，再登记用途。</p>}</ResourceState>
    {(recognition.error || (recognition.value && recognition.value.status !== 'READY')) && <Button
      onClick={() => { setReviewed(false); setRevision((value) => value + 1); }}>重新检查识别状态</Button>}
    <div className="library-preview">
      <OriginalPage documentId={item.id} filename={item.filename} initialPage={1} transfer={transfer}
        context={[]} evidence={[]} onLoaded={() => setPreviewReady(true)} onLoading={() => {
          setPreviewReady(false); setReviewed(false);
        }} onAccessLost={onAccessLost} />
    </div>
    <form className="form-stack" onSubmit={(event) => void submit(event)}>
      <Radio.Group aria-label="资料用途" value={purpose} disabled={pending}
        options={[{ label: '一般资料', value: 'general' }, { label: '合同', value: 'contract' }]}
        onChange={(event) => { setPurpose(event.target.value); setReviewed(false); setError(''); }} />
      <Checkbox checked={reviewed} disabled={!canReview || pending}
        onChange={(event) => setReviewed(event.target.checked)}>我已核对当前版本原件，并确认所选资料用途。</Checkbox>
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending}>取消</Button>
        <Button type="submit" variant="primary" disabled={!canReview || !reviewed || pending}>
          {pending ? '登记中…' : '确认登记用途'}
        </Button>
      </div>
    </form>
  </FormDrawer>;
}
