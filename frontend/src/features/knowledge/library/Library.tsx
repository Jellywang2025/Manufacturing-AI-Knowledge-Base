import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { FileText } from 'lucide-react';
import { Select } from 'antd';
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ContextType } from 'react';
import { Link, UNSAFE_DataRouterContext, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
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

const documentChangeMessages = { deleted: '资料已删除', replaced: '新版本已上传' } as const;
type DocumentChangeKind = keyof typeof documentChangeMessages;
type DocumentChange = { workspaceId: number; targetPathname: string; kind: DocumentChangeKind; scope: AbortSignal };
type LibraryRouter = NonNullable<ContextType<typeof UNSAFE_DataRouterContext>>['router'];
type DocumentHandoff = DocumentChange & {
  router: LibraryRouter; locationKey?: string; sync: () => void; clear: () => void;
};
let pendingDocumentHandoff: DocumentHandoff | undefined;

type DocumentListRevision = { getSnapshot: () => number; subscribe: (listener: () => void) => () => void; refresh: () => void };
const listRevisions = new WeakMap<Api, Map<number, DocumentListRevision>>();

function listRevision(api: Api, spaceId: number) {
  // Api 的身份已绑定当前登录会话及企业工作空间。删除回执只更新原资料空间。
  let spaces = listRevisions.get(api);
  if (!spaces) {
    spaces = new Map();
    listRevisions.set(api, spaces);
  }
  let state = spaces.get(spaceId);
  if (!state) {
    let revision = 0;
    const listeners = new Set<() => void>();
    state = {
      getSnapshot: () => revision,
      subscribe(listener) {
        listeners.add(listener);
        return () => { listeners.delete(listener); };
      },
      refresh() {
        revision += 1;
        for (const listener of listeners) listener();
      },
    };
    spaces.set(spaceId, state);
  }
  return state;
}

function navigateWithDocumentNotice(router: LibraryRouter, change: DocumentChange, search: string) {
  const sourceKey = router.state.location.key;
  pendingDocumentHandoff?.clear();
  const handoff: DocumentHandoff = { ...change, router, sync, clear };
  const stop = router.subscribe(sync);
  pendingDocumentHandoff = handoff;
  change.scope.addEventListener('abort', clear, { once: true });
  void router.navigate({ pathname: change.targetPathname, search }, { replace: true }).catch(clear);
  const destination = router.state.navigation.location ?? router.state.location;
  return destination.key !== sourceKey && destination.pathname === change.targetPathname && destination.search === search;

  function clear() {
    if (pendingDocumentHandoff === handoff) pendingDocumentHandoff = undefined;
    stop();
    change.scope.removeEventListener('abort', clear);
  }

  function sync(state = router.state) {
    if (state !== router.state) { clear(); return; }
    const { location, navigation, historyAction, blockers } = state;
    const next = navigation.location ?? location;
    if ([...blockers.values()].some((blocker) => blocker.state === 'blocked')) { clear(); return; }
    if (next.key === sourceKey) {
      if (handoff.locationKey) clear();
      return;
    }
    // 路由确认本次目标条目后才可领取，等待组件挂载期间若又导航则擦除。
    if (next.pathname !== change.targetPathname || next.search !== search || next.hash ||
      (handoff.locationKey && handoff.locationKey !== next.key) || (!navigation.location && historyAction !== 'REPLACE')) {
      clear();
    } else {
      handoff.locationKey = next.key;
    }
  }
}

export function Library({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const { documentId } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const router = useContext(UNSAFE_DataRouterContext)?.router;
  const [search, setSearch] = useSearchParams();
  const [revision, setRevision] = useState(0);
  const activeLocation = useRef<{ location: typeof location; api: Api; workspaceId?: number } | undefined>(undefined);
  const [notice, setNotice] = useState<string | { locationKey: string; workspaceId: number; kind: DocumentChangeKind; scope: AbortSignal }>();
  const [dialog, setDialog] = useState<'upload' | 'create' | 'edit'>();
  const [manualReview, setReviewScope] = useState<{ spaceId: number; documentId?: number }>();
  const canRead = profile.is_fde_admin || profile.permissions.includes('knowledge:read');
  const canManage = profile.is_fde_admin || profile.permissions.includes('knowledge:manage');
  const canUpload = profile.is_fde_admin || profile.permissions.includes('knowledge:upload');
  const target = search.get('workspace');
  const usable = workspace && (target === null || target === String(workspace.id));
  const workspaceId = usable ? workspace.id : undefined;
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
    activeLocation.current = { location, api, workspaceId };
    if (pendingDocumentHandoff?.router === router) pendingDocumentHandoff?.sync();
    const handoff = pendingDocumentHandoff;
    if (handoff && handoff.router === router && handoff.locationKey === location.key &&
      handoff.targetPathname === location.pathname) {
      handoff.clear();
      if (handoff.scope === signal && !signal.aborted && handoff.workspaceId === workspaceId) {
        setNotice({ locationKey: location.key, workspaceId, kind: handoff.kind, scope: signal });
      }
    } else {
      setNotice((current) => typeof current === 'object' &&
        (current.locationKey !== location.key || current.workspaceId !== workspaceId || current.scope !== signal) ? undefined : current);
    }
    return () => { activeLocation.current = undefined; };
  }, [api, location, router, signal, workspaceId]);
  useEffect(() => {
    if (directDocumentUnavailable) setReviewScope((previous) => previous?.documentId !== undefined ? undefined : previous);
  }, [directDocumentUnavailable]);

  const refresh = useCallback((message?: string) => {
    setDialog(undefined);
    setNotice(message);
    setRevision((value) => value + 1);
  }, []);

  function finishDocumentChange(targetPathname: string, kind: DocumentChangeKind) {
    const current = activeLocation.current;
    if (!current || current.location !== location || current.api !== api || current.workspaceId !== workspaceId ||
      workspaceId === undefined || signal?.aborted) return false;
    if (!router || !signal) {
      void navigate(`${targetPathname}${spaceQuery}`, { replace: true });
      return true;
    }
    if (router.state.location.key !== location.key || router.state.navigation.state !== 'idle') return false;
    return navigateWithDocumentNotice(router, { workspaceId, targetPathname, kind, scope: signal }, spaceQuery);
  }
  const noticeText = typeof notice === 'object'
    ? notice.locationKey === location.key && notice.workspaceId === workspaceId && notice.scope === signal && !signal.aborted
      ? documentChangeMessages[notice.kind] : undefined
    : notice;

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
      <Feedback message={noticeText} />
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
          spaceQuery={spaceQuery} revision={revision} search={search} setSearch={(next) => setSearch(next, { replace: true })}
          refresh={refresh} />}
        {documentId && (canRead || canManage) && <WorkbenchDrawer title="资料详情" inline onDismiss={() => navigate(`${libraryPath}${spaceQuery}`)}>
          {detail.error && <div className="library-detail-heading">
            <Feedback error={detail.error} /><Link to={`${libraryPath}${spaceQuery}`} className="text-button">返回资料库</Link>
          </div>}
          {!detail.error && <ResourceState state={detail}>{(item) =>
            <DocumentDetail key={`${workspace.id}:${item.id}`} api={api} item={item} transfer={transfer} revision={revision} backTo={`${libraryPath}${spaceQuery}`}
              canOpenContracts={canReadMapping(profile)} canRegisterPurpose={!profile.is_fde_admin && canRead && canManage}
              replace={canUpload ? replace : undefined}
              onChanged={refresh} onReplaced={(id) => { finishDocumentChange(`${libraryPath}/${id}`, 'replaced'); }}
              onDeleted={() => {
                if (signal?.aborted) return;
                // 正常返回的列表会自行读取，只有当前页面未切往目标时才失效原资料空间的列表。
                const navigated = finishDocumentChange(libraryPath, 'deleted');
                if (!navigated && item.space_id !== undefined) listRevision(api, item.space_id).refresh();
              }}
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
  const deletion = listRevision(api, spaceId);
  const deletionRevision = useSyncExternalStore(deletion.subscribe, deletion.getSnapshot);
  const state = usePagedResource<LibraryDocument>(api, `${spacesPath}/${spaceId}/documents?${query}`, revision + deletionRevision);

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
