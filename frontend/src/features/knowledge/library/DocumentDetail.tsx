import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Dropdown } from 'antd';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import { ConfirmDialog, FormDrawer } from '../../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { ContractLinkPanel } from '../contracts/ContractLinkPanel';
import { Calibration, CurrentEvidence, RecognitionStatus } from '../review/Calibration';
import { OriginalPage } from '../review/OriginalPage';
import { EditAccessForm } from './AccessForm';
import { DocumentPurposeForm } from './DocumentPurposeForm';
import { VersionForm } from './VersionForm';
import { documentOperation, useDocumentAccessLoss } from './access-loss';
import {
  accessNames, documentPath, scopeNames, statusNames,
  type Access, type FileStatus, type LibraryDocument, type LibraryTransfer, type PermissionLog, type Scope, type VersionTransfer,
} from './api';

const departmentAccessNames = {
  UNGRANTED: '未授权',
  DEPT_ONLY: '仅本部门',
  DEPT_AND_CHILD: '本部门及下级',
};

const personalAccessNames = { ...accessNames, UNSET: '未单独设置', DENY: '明确禁止' };

function logChange(log: PermissionLog) {
  switch (log.field) {
    case 'access':
      return [`${log.subject_name ?? '人员'}的实际权限`, accessNames[log.old_access as Access], accessNames[log.new_access as Access]];
    case 'scope':
      return ['授权范围', scopeNames[log.old_access as Scope], scopeNames[log.new_access as Scope]];
    case 'download':
      return ['下载原件', log.old_access === 'ALLOW' ? '允许' : '禁止', log.new_access === 'ALLOW' ? '允许' : '禁止'];
    case 'department':
      return [
        `部门 ${log.subject_name}（编号 ${log.subject_dept_id}）`,
        departmentAccessNames[log.old_access as keyof typeof departmentAccessNames],
        departmentAccessNames[log.new_access as keyof typeof departmentAccessNames],
      ];
  }
}

function Logs({ api, id, revision, onAccessLost }: { api: Api; id: number; revision: number; onAccessLost: (message: string) => void }) {
  const resource = useResource<PermissionLog[]>(api, `${documentPath(id)}/permission-logs`, revision);
  useDocumentAccessLoss(resource, onAccessLost);
  return <section className="library-logs" aria-label="权限日志">
    <h3>权限日志</h3>
    <ResourceState state={resource}>{(logs) => logs.length ? <ol>
      {logs.map((log) => {
        const effective = logChange(log);
        const before = log.old_personal_access;
        const after = log.new_personal_access;
        return <li key={log.id}>
          {before && after && <p>{log.actor_name}将「{log.subject_name ?? '人员'}的个人授权」由{personalAccessNames[before]}调整为{personalAccessNames[after]}</p>}
          {effective && <p>{log.actor_name}将「{effective[0]}」由{effective[1]}调整为{effective[2]}</p>}
          <time dateTime={log.created_at}>{new Date(log.created_at).toLocaleString('zh-CN', { hour12: false })}</time>
        </li>;
      })}
    </ol> : <p className="muted">暂无权限变更。</p>}</ResourceState>
  </section>;
}

export function DocumentDetail({ api, item, transfer, revision, backTo, canOpenContracts, canRegisterPurpose, replace,
  onChanged, onReview, onReplaced, onDeleted }: {
  api: Api; item: LibraryDocument; transfer: LibraryTransfer; revision: number; backTo: string;
  canOpenContracts: boolean; canRegisterPurpose: boolean; replace?: VersionTransfer;
  onChanged: (message?: string) => void; onReview: () => void; onReplaced: (id: number) => void; onDeleted: () => void;
}) {
  const [showPreview, setShowPreview] = useState(false);
  const [purposeTarget, setPurposeTarget] = useState<{ transfer: LibraryTransfer; api: Api; version: string }>();
  const [showLogs, setShowLogs] = useState(false);
  const [editing, setEditing] = useState(false);
  const [showCalibration, setShowCalibration] = useState(false);
  const [showEvidence, setShowEvidence] = useState(false);
  const [showRecognition, setShowRecognition] = useState(false);
  const [showContracts, setShowContracts] = useState(false);
  const [lifecycle, setLifecycle] = useState<'replace' | 'status' | 'delete'>();
  const [accessError, setAccessError] = useState<string>();
  const currentDownload = useRef<AbortController | null>(null);
  const active = useRef(false);
  const [downloadFeedback, setDownloadFeedback] = useState<{ pending?: boolean; error?: string; message?: string }>({});
  useLayoutEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
      currentDownload.current?.abort();
    };
  }, []);
  useLayoutEffect(() => {
    setDownloadFeedback({});
    return () => {
      currentDownload.current?.abort();
      currentDownload.current = null;
    };
  }, [api, item.id, item.can_download, transfer]);
  const accessLost = useCallback((message: string) => {
    if (!active.current) return;
    active.current = false;
    currentDownload.current?.abort();
    setAccessError(message);
    onChanged();
  }, [onChanged]);

  async function download() {
    if (!active.current || !item.can_download || currentDownload.current) return;
    const controller = new AbortController();
    currentDownload.current = controller;
    setDownloadFeedback({ pending: true });
    try {
      await documentOperation(() => transfer.download(item, controller.signal), accessLost);
      if (!controller.signal.aborted && currentDownload.current === controller) setDownloadFeedback({ message: '原件已保存' });
    } catch (error) {
      if (!controller.signal.aborted && currentDownload.current === controller) setDownloadFeedback({ error: errorMessage(error) });
    } finally {
      if (currentDownload.current === controller) currentDownload.current = null;
    }
  }

  if (accessError) return <Feedback error={accessError} />;
  const purposeVersion = canRegisterPurpose && item.can_read && item.can_manage && item.status === 'ACTIVE'
    && !item.excluded_from_formal_qa && item.version?.trim() ? item.version : undefined;
  return <>
    <div className="library-detail-heading">
      <h2>{item.filename}</h2>
      <Link to={backTo} className="text-button" aria-label="关闭资料详情">关闭</Link>
    </div>
    {item.can_read && <dl className="library-document-meta">
      <div><dt>文件版本</dt><dd>{item.version ?? '版本不明'}</dd></div>
      <div><dt>有效状态</dt><dd>{item.status ? statusNames[item.status] : '状态不明'}</dd></div>
    </dl>}
    {item.excluded_from_formal_qa && <p className="library-warning">未作为正式问答依据</p>}
    {!item.can_read && <p className="muted">{item.can_manage ? '当前账号无正文阅读权限。' : '仅能看到文件名'}</p>}
    {item.can_read && item.allow_download === false && <p className="muted">仅在线带水印预览</p>}
    {(item.can_read || item.can_manage) && <div className="library-actions">
      {item.can_read && <Button variant="primary" onClick={() => setShowPreview(!showPreview)}>
        {showPreview ? '关闭预览' : '在线预览'}
      </Button>}
      {item.can_download && <Button onClick={() => void download()} disabled={downloadFeedback.pending}>下载原件</Button>}
      {item.can_manage && item.space_id != null && <Button onClick={() => setEditing(true)}>编辑授权</Button>}
      {purposeVersion && <Button onClick={() => setPurposeTarget({ api, transfer, version: purposeVersion })}>
        核验资料用途
      </Button>}
      {item.can_manage && <Dropdown trigger={['click']} menu={{ items: [
        ...(replace ? [{ key: 'replace', label: '上传新版本', onClick: () => setLifecycle('replace') }] : []),
        { key: 'status', label: '修改有效状态', onClick: () => setLifecycle('status') },
        { key: 'delete', label: '删除资料', danger: true, onClick: () => setLifecycle('delete') },
      ] }}><Button>资料管理</Button></Dropdown>}
      <Button onClick={() => setShowLogs(!showLogs)} aria-expanded={showLogs}>权限日志</Button>
      {item.can_read && <>
        {canOpenContracts && <Button onClick={() => setShowContracts(!showContracts)} aria-expanded={showContracts}>合同关联</Button>}
        <Button onClick={onReview}>资料复核</Button>
        <Button onClick={() => setShowRecognition(!showRecognition)} aria-expanded={showRecognition}>文字识别</Button>
        <Button onClick={() => setShowEvidence(!showEvidence)} aria-expanded={showEvidence}>有效证据</Button>
        <Button onClick={() => setShowCalibration(!showCalibration)} aria-expanded={showCalibration}>校准日志</Button>
      </>}
    </div>}
    <Feedback message={downloadFeedback.message} error={downloadFeedback.error} />
    {item.can_read && showPreview && <div className="library-preview"><OriginalPage documentId={item.id} filename={item.filename}
      initialPage={1} transfer={transfer} context={[]} evidence={[]} onAccessLost={accessLost} /></div>}
    {(item.can_read || item.can_manage) && showLogs && <Logs api={api} id={item.id} revision={revision} onAccessLost={accessLost} />}
    {item.can_read && showRecognition && <RecognitionStatus api={api} id={item.id} writable={item.can_manage === true} onAccessLost={accessLost} />}
    {purposeVersion && purposeTarget?.version === purposeVersion && purposeTarget.api === api && purposeTarget.transfer === transfer &&
      <DocumentPurposeForm api={api} item={item} transfer={transfer} version={purposeVersion}
        close={() => setPurposeTarget(undefined)} onAccessLost={accessLost} saved={() => {
          setPurposeTarget(undefined);
          onChanged('资料用途已登记。');
        }} />}
    {item.can_read && showEvidence && <CurrentEvidence api={api} item={item} transfer={transfer} revision={revision} onAccessLost={accessLost} />}
    {item.can_read && showCalibration && <Calibration api={api} item={item} transfer={transfer} revision={revision} onAccessLost={accessLost} />}
    {item.can_read && canOpenContracts && showContracts &&
      <ContractLinkPanel api={api} documentId={item.id} canManage={item.can_manage === true} onAccessLost={accessLost} />}
    {editing && item.can_manage && <EditAccessForm api={api} item={item} onClose={() => setEditing(false)}
      onSaved={() => {
        if (!active.current) return;
        setEditing(false);
        onChanged('文件授权已保存');
      }} onAccessLost={accessLost} />}
    {item.can_manage && replace && lifecycle === 'replace' && <VersionForm item={item} replace={replace}
      close={() => setLifecycle(undefined)} saved={onReplaced} onAccessLost={accessLost} />}
    {item.can_manage && (lifecycle === 'status' || lifecycle === 'delete') && <DocumentLifecycle item={item} api={api}
      operation={lifecycle} close={() => setLifecycle(undefined)} onAccessLost={accessLost} saved={() => {
        if (active.current) setLifecycle(undefined);
        if (lifecycle === 'delete') onDeleted();
        else if (active.current) onChanged('文件状态已更新');
      }} />}
  </>;
}

function DocumentLifecycle({ item, api, operation, close, saved, onAccessLost }: {
  item: LibraryDocument; api: Api; operation: 'status' | 'delete'; close: () => void; saved: () => void;
  onAccessLost: (message: string) => void;
}) {
  const action = useMutation();
  const path = documentPath(item.id);
  if (operation === 'delete') return <ConfirmDialog title="删除资料" onDismiss={action.pending ? undefined : close}>
    <p>确认删除「{item.filename}」？删除后此资料无法继续查阅或用于回答。</p>
    <Feedback error={action.result.error} />
    <div className="form-actions"><Button onClick={close} disabled={action.pending}>取消</Button>
      <Button variant="danger" disabled={action.pending} onClick={() => void action.run(async () => {
        await documentOperation(() => api(path, { method: 'DELETE' }), onAccessLost);
        saved();
      }, '')}>确认删除</Button></div>
  </ConfirmDialog>;
  return <FormDrawer title="修改有效状态" onDismiss={action.pending ? undefined : close}>
    <form className="form-stack" onSubmit={(event) => {
      event.preventDefault();
      const status = new FormData(event.currentTarget).get('status') as FileStatus;
      void action.run(async () => {
        await documentOperation(() => api(`${path}/status`, { method: 'PUT', body: { status } }), onAccessLost);
        saved();
      }, '');
    }}>
      <Field label="有效状态"><select name="status" defaultValue={item.status ?? 'UNKNOWN'}>
        {Object.entries(statusNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></Field>
      <Feedback error={action.result.error} />
      <div className="form-actions"><Button data-drawer-dismiss disabled={action.pending}>取消</Button>
        <Button type="submit" variant="primary" disabled={action.pending}>保存状态</Button></div>
    </form>
  </FormDrawer>;
}
