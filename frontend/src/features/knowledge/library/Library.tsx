import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { FileText } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { canReadMapping } from '../../ontology/mapping/types';
import type { Profile, Workspace } from '../../system/types';
import { ReviewWorkspace } from '../review/ReviewWorkspace';
import { UploadForm } from './AccessForm';
import { DocumentDetail } from './DocumentDetail';
import { SpaceForm } from './SpaceForm';
import {
  createLibraryTransfer, documentPath, libraryPath, spacesPath, statusNames,
  type LibraryDocument, type Space,
} from './api';
import './library.css';
import '../review/review.css';

export function Library({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const { documentId } = useParams();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState<string>();
  const [dialog, setDialog] = useState<'upload' | 'create' | 'edit'>();
  const [manualReview, setReviewScope] = useState<{ spaceId: number; documentId?: number }>();
  const canRead = profile.is_fde_admin || profile.permissions.includes('knowledge:read');
  const canManage = profile.is_fde_admin || profile.permissions.includes('knowledge:manage');
  const canUpload = profile.is_fde_admin || profile.permissions.includes('knowledge:upload');
  const spaces = useResource<Space[]>(api, workspace && (canRead || canManage || canUpload) ? spacesPath : null, revision);
  const detail = useResource<LibraryDocument>(api, workspace && documentId && (canRead || canManage)
    ? documentPath(documentId) : null, revision);
  const requestedSpace = search.get('space');
  const requestedReview = search.get('review') === '1' && requestedSpace !== null;
  const selectedId = detail.value?.space_id ?? Number(requestedSpace);
  const active = spaces.value?.find((space) => space.id === selectedId)
    ?? (requestedReview ? undefined : spaces.value?.[0]);
  function libraryQuery(spaceId?: string | number) {
    const params = new URLSearchParams();
    if (spaceId !== undefined) params.set('space', String(spaceId));
    if (profile.is_fde_admin && workspace && search.get('workspace') === String(workspace.id)) {
      params.set('workspace', String(workspace.id));
    }
    return params.size ? `?${params.toString()}` : '';
  }
  const spaceQuery = libraryQuery(active?.id);
  const reviewScope = requestedReview
    ? (active ? { spaceId: active.id, documentId: undefined } : undefined)
    : manualReview ?? (active && search.get('review') === '1' ? { spaceId: active.id, documentId: undefined } : undefined);
  const documents = useResource<LibraryDocument[]>(api, active && (canRead || canManage)
    ? `${spacesPath}/${active.id}/documents` : null, revision);
  const transfer = useMemo(() => createLibraryTransfer(token, workspace?.id ?? null, logout, signal), [token, workspace?.id, logout, signal]);

  function refresh(message: string) {
    setDialog(undefined);
    setNotice(message);
    setRevision((value) => value + 1);
  }

  return <div className="page-stack library-page">
    <div className="page-heading"><h1>企业资料库</h1></div>
    {!workspace && <section className="panel empty-panel">请先选择企业工作空间。</section>}
    {workspace && !canRead && !canManage && !canUpload && <Feedback error="当前账号没有资料库操作权限。" />}
    {workspace && (canRead || canUpload || canManage) && <>
      <section className="panel library-toolbar" aria-label="资料空间">
        <ResourceState state={spaces}>{(items) => items.length ? <Field label="资料空间">
          <select value={active?.id ?? ''} onChange={(event) => {
            setNotice(undefined);
            setReviewScope(undefined);
            navigate(`${libraryPath}${libraryQuery(event.target.value)}`);
          }}>
            {!active && <option value="" disabled>选择资料空间</option>}
            {items.map((space) => <option key={space.id} value={space.id}>{space.name}</option>)}
          </select>
        </Field> : <p className="muted">暂无可访问的资料空间。</p>}</ResourceState>
        <div className="library-actions">
          {active && <Button onClick={() => {
            setNotice(undefined);
            setRevision((value) => value + 1);
          }}>刷新资料</Button>}
          {active && canRead && !documentId && !reviewScope &&
            <Button onClick={() => setReviewScope({ spaceId: active.id })}>资料复核</Button>}
          {canManage && active && <Button onClick={() => setDialog('edit')}>编辑空间</Button>}
          {canManage && <Button onClick={() => setDialog('create')}>新建资料空间</Button>}
          {canUpload && active && <Button variant="primary" onClick={() => setDialog('upload')}>上传文件</Button>}
        </div>
      </section>
      <Feedback message={notice} />
      {requestedReview && spaces.value && !active && <Feedback error="指定的资料空间已不可用或您无权访问。" />}
      {reviewScope && canRead && <ReviewWorkspace key={`${reviewScope.spaceId}-${reviewScope.documentId}-${revision}`}
        api={api} transfer={transfer} spaceId={reviewScope.spaceId} documentId={reviewScope.documentId}
        revision={revision} canReview={canManage && (!reviewScope.documentId || detail.value?.can_manage === true)}
        onClose={() => {
          setReviewScope(undefined);
          if (search.has('review')) navigate(`${libraryPath}${spaceQuery}`, { replace: true });
          setRevision((value) => value + 1);
        }} />}
      {!reviewScope && <div className="library-content">
        {active && (canRead || canManage) && <section className="panel library-list" aria-label="资料列表">
          <ResourceState state={documents}>{(items) => items.length ? <ul>
            {items.map((item) => <li key={item.id}>
              <Link to={`${libraryPath}/${item.id}${spaceQuery}`} aria-current={documentId === String(item.id) ? 'page' : undefined}>
                <FileText size={17} aria-hidden="true" />
                <span className="library-file-name">{item.filename}</span>
                {item.excluded_from_formal_qa && <span className="library-warning">未作为正式问答依据</span>}
                {item.status && !item.excluded_from_formal_qa && <span className="muted">{statusNames[item.status]}</span>}
                {!item.can_read && !item.can_manage && <span className="muted">仅能看到文件名</span>}
              </Link>
            </li>)}
          </ul> : <p className="muted">此空间暂无可见资料。</p>}</ResourceState>
        </section>}
        {documentId && (canRead || canManage) && <WorkbenchDrawer title="资料详情" inline onDismiss={() => navigate(`${libraryPath}${spaceQuery}`)}>
          {detail.error && <div className="library-detail-heading">
            <Feedback error={detail.error} /><Link to={`${libraryPath}${spaceQuery}`} className="text-button">返回资料库</Link>
          </div>}
          {!detail.error && <ResourceState state={detail}>{(item) =>
            <DocumentDetail key={item.id} api={api} item={item} transfer={transfer} revision={revision} backTo={`${libraryPath}${spaceQuery}`}
              canOpenContracts={canReadMapping(profile)}
              onChanged={() => refresh('文件授权已保存')}
              onReview={() => { if (active) setReviewScope({ spaceId: active.id, documentId: item.id }); }} />
          }</ResourceState>}
        </WorkbenchDrawer>}
      </div>}
      {dialog === 'upload' && active && <UploadForm api={api} transfer={transfer} space={active.id} profile={profile}
        onClose={() => setDialog(undefined)} onSaved={() => refresh('文件已上传')} />}
      {(dialog === 'create' || dialog === 'edit') && <SpaceForm api={api} space={dialog === 'edit' ? active : undefined}
        onClose={() => setDialog(undefined)} onSaved={(space) => {
          navigate(`${libraryPath}${libraryQuery(space.id)}`);
          refresh('资料空间已保存');
        }} />}
    </>}
  </div>;
}
