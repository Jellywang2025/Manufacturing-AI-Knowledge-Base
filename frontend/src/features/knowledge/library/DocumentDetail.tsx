import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, ResourceState } from '../../../components/Controls';
import { errorMessage, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { ContractLinkPanel } from '../contracts/ContractLinkPanel';
import { Calibration, CurrentEvidence, RecognitionStatus } from '../review/Calibration';
import { EditAccessForm } from './AccessForm';
import {
  accessNames, documentPath, scopeNames, statusNames,
  type Access, type LibraryDocument, type LibraryTransfer, type PermissionLog, type Scope,
} from './api';

function Preview({ item, transfer }: { item: LibraryDocument; transfer: LibraryTransfer }) {
  const [page, setPage] = useState(1);
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState<{ page: number; retry: number; url?: string; pages?: number; error?: string }>();
  useEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    transfer.preview(item.id, page, controller.signal).then(
      (preview) => {
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(preview.blob);
        setState({ page, retry, url, pages: preview.pages });
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setState({ page, retry, error: errorMessage(error) });
      },
    );
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [item.id, page, retry, transfer]);
  const displayed = state?.page === page && state.retry === retry ? state : undefined;
  return <div className="library-preview">
    {displayed?.error && <div><Feedback error={displayed.error} />
      <Button onClick={() => setRetry((value) => value + 1)}>重新加载</Button></div>}
    {!displayed && <p role="status" className="muted">正在加载第 {page} 页…</p>}
    {displayed?.url && <img src={displayed.url} alt={`${item.filename}，第 ${page} 页`}
      draggable={false} />}
    {!!state?.pages && state.pages > 1 && <div className="library-pagination">
      <Button onClick={() => setPage(page - 1)} disabled={page <= 1 || !displayed}>上一页</Button>
      <span>第 {page} / {state.pages} 页</span>
      <Button onClick={() => setPage(page + 1)} disabled={page >= state.pages || !displayed}>下一页</Button>
    </div>}
  </div>;
}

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

function Logs({ api, id, revision }: { api: Api; id: number; revision: number }) {
  const resource = useResource<PermissionLog[]>(api, `${documentPath(id)}/permission-logs`, revision);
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

export function DocumentDetail({ api, item, transfer, revision, backTo, canOpenContracts, onChanged, onReview }: {
  api: Api; item: LibraryDocument; transfer: LibraryTransfer; revision: number; backTo: string;
  canOpenContracts: boolean;
  onChanged: () => void; onReview: () => void;
}) {
  const [showPreview, setShowPreview] = useState(false);
  const [showLogs, setShowLogs] = useState(false);
  const [editing, setEditing] = useState(false);
  const [showCalibration, setShowCalibration] = useState(false);
  const [showEvidence, setShowEvidence] = useState(false);
  const [showRecognition, setShowRecognition] = useState(false);
  const [showContracts, setShowContracts] = useState(false);
  const currentDownload = useRef<AbortController | null>(null);
  const mutation = useMutation();
  useEffect(() => () => currentDownload.current?.abort(), []);

  function download() {
    const controller = new AbortController();
    currentDownload.current = controller;
    void mutation.run(() => transfer.download(item, controller.signal), '原件已保存');
  }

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
      {item.can_download && <Button onClick={download} disabled={mutation.pending}>下载原件</Button>}
      {item.can_manage && item.space_id != null && <Button onClick={() => setEditing(true)}>编辑授权</Button>}
      <Button onClick={() => setShowLogs(!showLogs)} aria-expanded={showLogs}>权限日志</Button>
      {item.can_read && <>
        {canOpenContracts && <Button onClick={() => setShowContracts(!showContracts)} aria-expanded={showContracts}>合同关联</Button>}
        <Button onClick={onReview}>资料复核</Button>
        <Button onClick={() => setShowRecognition(!showRecognition)} aria-expanded={showRecognition}>文字识别</Button>
        <Button onClick={() => setShowEvidence(!showEvidence)} aria-expanded={showEvidence}>有效证据</Button>
        <Button onClick={() => setShowCalibration(!showCalibration)} aria-expanded={showCalibration}>校准日志</Button>
      </>}
    </div>}
    <Feedback {...mutation.result} />
    {item.can_read && showPreview && <Preview item={item} transfer={transfer} />}
    {(item.can_read || item.can_manage) && showLogs && <Logs api={api} id={item.id} revision={revision} />}
    {item.can_read && showRecognition && <RecognitionStatus api={api} id={item.id} writable={item.can_manage === true} />}
    {item.can_read && showEvidence && <CurrentEvidence api={api} item={item} transfer={transfer} revision={revision} />}
    {item.can_read && showCalibration && <Calibration api={api} item={item} transfer={transfer} revision={revision} />}
    {item.can_read && canOpenContracts && showContracts &&
      <ContractLinkPanel api={api} documentId={item.id} canManage={item.can_manage === true} />}
    {editing && item.can_manage && <EditAccessForm api={api} item={item} onClose={() => setEditing(false)}
      onSaved={() => { setEditing(false); onChanged(); }} />}
  </>;
}
