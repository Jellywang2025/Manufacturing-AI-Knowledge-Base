import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { FileText } from 'lucide-react';
import { Select } from 'antd';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { usePagedResource, useResource } from '../../../lib/use-resource';
import { canReadMapping } from '../../ontology/mapping/types';
import type { Profile, Workspace } from '../../system/types';
import { ReviewWorkspace } from '../review/ReviewWorkspace';
import { UploadForm } from './AccessForm';
import { DocumentDetail } from './DocumentDetail';
import { SpaceForm } from './SpaceForm';
import { isDocumentAccessDenied } from './access-loss';
import {
  createLibraryTransfer, createVersionTransfer, documentPath, libraryPath, spacesPath, statusNames,
  type LibraryDocument, type Space,
} from './api';
import './library.css';
import '../review/review.css';

export function Library({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const { documentId } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [search, setSearch] = useSearchParams();
  const [revision, setRevision] = useState(0);
  const [listRevision, setListRevision] = useState(0);
  const activeLocation = useRef<typeof location | undefined>(undefined);
  const [notice, setNotice] = useState<string>();
  const [dialog, setDialog] = useState<'upload' | 'create' | 'edit'>();
  const [manualReview, setReviewScope] = useState<{ spaceId: number; documentId?: number }>();
  const canRead = profile.is_fde_admin || profile.permissions.includes('knowledge:read');
  const canManage = profile.is_fde_admin || profile.permissions.includes('knowledge:manage');
  const canUpload = profile.is_fde_admin || profile.permissions.includes('knowledge:upload');
  const target = search.get('workspace');
  const usable = workspace && (target === null || target === String(workspace.id));
  const spaces = useResource<Space[]>(api, usable && (canRead || canManage || canUpload) ? spacesPath : null, revision);
  const detail = useResource<LibraryDocument>(api, usable && documentId && (canRead || canManage)
    ? documentPath(documentId) : null, revision, false, true);
  const requestedSpace = search.get('space');
  const requestedReview = search.get('review') === '1' && requestedSpace !== null;
  const selectedId = detail.value?.space_id ?? Number(requestedSpace);
  const active = spaces.error ? undefined : spaces.value?.find((space) => space.id === selectedId)
    ?? (requestedReview ? undefined : spaces.value?.[0]);
  function libraryQuery(spaceId?: string | number, keepGrid = true) {
    const params = new URLSearchParams();
    if (spaceId !== undefined) params.set('space', String(spaceId));
    if (profile.is_fde_admin && workspace && search.get('workspace') === String(workspace.id)) {
      params.set('workspace', String(workspace.id));
    }
    if (keepGrid) for (const key of ['q', 'status', 'p', 'size']) {
      const value = search.get(key);
      if (value) params.set(key, value);
    }
    return params.size ? `?${params.toString()}` : '';
  }
  const spaceQuery = libraryQuery(active?.id);
  const directDocumentUnavailable = isDocumentAccessDenied(detail.errorStatus) || detail.value?.can_read === false;
  const localReview = manualReview?.documentId !== undefined && directDocumentUnavailable ? undefined : manualReview;
  const reviewScope = requestedReview
    ? (active ? { spaceId: active.id, documentId: undefined } : undefined)
    : localReview ?? (active && search.get('review') === '1' ? { spaceId: active.id, documentId: undefined } : undefined);
  // 同一文件的 200 回执也可能改变原件授权，预览与下载均须进入新的请求世代。
  const documentAuthority = JSON.stringify([documentId, requestedSpace, detail.value?.id, detail.value?.space_id,
    detail.value?.version, detail.value?.can_read, detail.value?.can_download, detail.value?.allow_download]);
  const transfer = useMemo(() => ({ authority: documentAuthority,
    value: createLibraryTransfer(token, workspace?.id ?? null, logout, signal),
  }), [token, workspace?.id, logout, signal, documentAuthority]).value;
  const replace = useMemo(() => createVersionTransfer(token, workspace?.id ?? null, logout, signal), [token, workspace?.id, logout, signal]);

  useLayoutEffect(() => {
    activeLocation.current = location;
    return () => { activeLocation.current = undefined; };
  }, [location]);
  useEffect(() => {
    if (directDocumentUnavailable) setReviewScope((previous) => previous?.documentId !== undefined ? undefined : previous);
  }, [directDocumentUnavailable]);

  const refresh = useCallback((message?: string) => {
    setDialog(undefined);
    setNotice(message);
    setRevision((value) => value + 1);
  }, []);

  function finishDocumentChange(destination: string, message: string) {
    const current = activeLocation.current;
    if (!current) return;
    if (current === location) {
      navigate(destination, { replace: true });
      refresh(message);
    } else if (current.pathname === location.pathname) {
      setRevision((value) => value + 1);
    } else {
      setListRevision((value) => value + 1);
    }
  }

  return <div className="page-stack library-page">
    <div className="page-heading"><h1>企业资料库</h1></div>
    {!usable && <section className="panel empty-panel">{target === null ? '请先选择企业工作空间。' : '指定的企业工作空间已不可用。'}</section>}
    {usable && !canRead && !canManage && !canUpload && <Feedback error="当前账号没有资料库操作权限。" />}
    {usable && (canRead || canUpload || canManage) && <>
      <section className="panel library-toolbar" aria-label="资料空间">
        <ResourceState state={spaces}>{(items) => items.length ? <Field label="资料空间">
          <select value={active?.id ?? ''} onChange={(event) => {
            setNotice(undefined);
            setReviewScope(undefined);
            navigate(`${libraryPath}${libraryQuery(event.target.value, false)}`);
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
        {active && (canRead || canManage) && <DocumentList api={api} spaceId={active.id} current={documentId}
          spaceQuery={spaceQuery} revision={revision + listRevision} search={search} setSearch={(next) => setSearch(next, { replace: true })}
          refresh={refresh} />}
        {documentId && (canRead || canManage) && <WorkbenchDrawer title="资料详情" inline onDismiss={() => navigate(`${libraryPath}${spaceQuery}`)}>
          {detail.error && <div className="library-detail-heading">
            <Feedback error={detail.error} /><Link to={`${libraryPath}${spaceQuery}`} className="text-button">返回资料库</Link>
          </div>}
          {!detail.error && <ResourceState state={detail}>{(item) =>
            <DocumentDetail key={`${workspace.id}:${item.id}`} api={api} item={item} transfer={transfer} revision={revision} backTo={`${libraryPath}${spaceQuery}`}
              canOpenContracts={canReadMapping(profile)} replace={canUpload ? replace : undefined}
              onChanged={refresh} onReplaced={(id) => finishDocumentChange(`${libraryPath}/${id}${spaceQuery}`, '新版本已上传')}
              onDeleted={() => finishDocumentChange(`${libraryPath}${spaceQuery}`, '资料已删除')}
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

function DocumentList({ api, spaceId, current, spaceQuery, revision, search, setSearch, refresh }: {
  api: Api; spaceId: number; current?: string; spaceQuery: string; revision: number;
  search: URLSearchParams; setSearch: (next: URLSearchParams) => void; refresh: () => void;
}) {
  const keyword = search.get('q')?.slice(0, 120) ?? '';
  const status = search.get('status') ?? '';
  const size = [20, 50, 100].find((value) => value === Number(search.get('size'))) ?? 20;
  const requestedPage = Number(search.get('p'));
  const page = Number.isInteger(requestedPage) && requestedPage > 0 && requestedPage <= 20_000_000 ? requestedPage : 1;
  const query = new URLSearchParams({ limit: String(size), offset: String((page - 1) * size) });
  if (keyword.trim()) query.set('q', keyword.trim());
  if (Object.hasOwn(statusNames, status)) query.set('status', status);
  const state = usePagedResource<LibraryDocument>(api, `${spacesPath}/${spaceId}/documents?${query}`, revision);

  function update(values: Record<string, string | undefined>) {
    const next = new URLSearchParams(search);
    for (const [name, value] of Object.entries(values)) {
      if (value) next.set(name, value);
      else next.delete(name);
    }
    setSearch(next);
  }

  return <section className="panel library-list" aria-label="资料列表">
    <Feedback error={state.error} />
    <BusinessTable id="documents" rowKey="id" rows={state.error ? [] : state.value?.items ?? []} loading={state.pending}
      onRefresh={refresh} empty="此空间暂无可见资料"
      toolbar={[<Select key="status" aria-label="文件状态" placeholder="文件状态" allowClear value={status || undefined}
        options={Object.entries(statusNames).map(([value, label]) => ({ value, label }))}
        onChange={(value) => update({ status: value, p: undefined })} />]}
      remote={{ total: state.value?.total ?? 0, page, size, keyword, onKeyword: (q) => update({ q, p: undefined }),
        onPage: (next, pageSize) => update({ p: String(next), size: String(pageSize) }) }}
      columns={[
        { title: '文件名称', dataIndex: 'filename', render: (_, item) => <Link to={`${libraryPath}/${item.id}${spaceQuery}`}
          aria-current={current === String(item.id) ? 'page' : undefined}>
          <FileText size={15} aria-hidden="true" /> <span className="library-file-name">{item.filename}</span>
        </Link> },
        { title: '有效状态', dataIndex: 'status', render: (_, item) => !item.can_read && !item.can_manage ? '仅能看到文件名' :
          item.excluded_from_formal_qa ? <span className="library-warning">未作为正式问答依据</span>
            : item.status ? statusNames[item.status] : '—' },
      ]} />
  </section>;
}
