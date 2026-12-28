import { WorkbenchDrawer, useDiscardChanges } from '../../../components/WorkbenchDrawer';
import { BusinessTable } from '../../../components/BusinessTable';
import { CheckCircle2, FileCode2, History, Link2, X } from 'lucide-react';
import { lazy, Suspense, useCallback, useContext, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState,
  type Dispatch, type Ref, type SetStateAction } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, Field } from '../../../components/Controls';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { useMutation, useResource } from '../../../lib/use-resource';
import { historyNumber, historyQuery, readHistoryRestore } from '../../history/api';
import { historyDate } from '../../history/catalog';
import { HistoryBusinessActive, useHistoryRecheck, useHistoryRequestApi } from '../../history/use-history-recheck';
import type { Profile } from '../../system/types';
import { canRestoreMapping, mappingHistoryRevision, useMappingRestoreAccess } from './history-access';
import { BindingEditor, ConfirmJoin, JoinEditor } from './MappingEditors';
import {
  emptyDraft, endpoints, fileBatches, joinId, type Binding, type Draft, type Join, type JoinPath, type PathCode,
  type Source, type Template, type Validation, type Version, type VersionSummary,
} from './types';
import { useSourceColumns } from './use-source-columns';
import './mapping.css';

const MappingCanvas = lazy(() => import('./MappingCanvas'));
const ChangeDiff = lazy(async () => ({ default: (await import('../../../components/diff/ChangeDiff')).ChangeDiff }));

function readRestoreIntent(search: URLSearchParams) {
  // 缺少对比参数与显式给出无效参数属于不同意图。
  const keys = ['workspace', historyQuery('panel'), historyQuery('restore'), historyQuery('restorePeer')];
  return JSON.stringify(keys.map((key) => search.getAll(key)));
}

type LocalMappingDraft = { scope: Api; baseVersion?: number; draft: Draft };

export function MappingPage({ api, hasWorkspace, canEdit }: {
  api: Api; hasWorkspace: boolean; canEdit: boolean;
}) {
  const [retry, setRetry] = useState(0);
  const [localDraft, setLocalDraft] = useState<LocalMappingDraft>();
  const templates = useResource<Template>(api, hasWorkspace ? `${endpoints}/templates` : null, retry);
  const sources = useResource<Source[]>(api, hasWorkspace ? `${endpoints}/sources` : null, retry);
  const history = useResource<VersionSummary[]>(api, hasWorkspace ? `${endpoints}/versions` : null, retry);
  const latest = history.value?.[0];
  const published = useResource<Version>(api, latest ? `${endpoints}/versions/${latest.id}` : null, retry);
  const [search, , write] = useOptionalSearch();
  const active = !search.has(historyQuery('panel'));
  const restoreIntent = readRestoreIntent(search);
  const latestSearch = useRef({ search, write });
  useLayoutEffect(() => { latestSearch.current = { search, write }; }, [search, write]);
  const matchesRestoreIntent = useCallback((expected: string) => readRestoreIntent(latestSearch.current.search) === expected, []);
  const cancelRestore = useCallback((expected?: string) => {
    if (expected !== undefined && !matchesRestoreIntent(expected)) return;
    const current = latestSearch.current;
    const next = new URLSearchParams(current.search);
    if (next.has(historyQuery('panel'))) return;
    if (!next.has(historyQuery('restore')) && !next.has(historyQuery('restorePeer'))) return;
    next.delete(historyQuery('restore'));
    next.delete(historyQuery('restorePeer'));
    current.write(next);
  }, [matchesRestoreIntent]);
  const restore = readHistoryRestore(search);
  const restoreProblem = active && hasWorkspace && restore.requested
    ? !canEdit ? '403 · 当前账号无权恢复映射草稿'
      : restore.invalid ? '当前范围内没有指定的映射版本' : undefined
    : undefined;
  const restoreId = active && hasWorkspace && canEdit ? restore.id : undefined;
  const error = templates.error ?? sources.error ?? history.error ?? published.error;
  const accessLost = [templates, sources, history, published].some(({ errorStatus }) => errorStatus === 401 || errorStatus === 403);
  useLayoutEffect(() => {
    setLocalDraft((current) => current && (current.scope !== api || !hasWorkspace || !canEdit || accessLost) ? undefined : current);
  }, [api, hasWorkspace, canEdit, accessLost]);

  return <div className="page-stack mapping-page">
    <div className="page-heading"><h1>对象与表映射</h1></div>
    {!hasWorkspace ? <section className="panel empty-panel">请先选择企业工作空间。</section>
      : error ? <section className="panel mapping-editor"><Feedback error={error} />
        <Button onClick={() => setRetry(retry + 1)}>重新加载</Button></section>
        : templates.value && sources.value && history.value && (!latest || published.value)
          ? <MappingWorkbench api={api} template={templates.value} sources={sources.value}
            initial={published.value} active={active} canEdit={canEdit}
            localDraft={canEdit && !accessLost ? localDraft : undefined} setLocalDraft={setLocalDraft}
            restoreId={restoreId} pairedRestoreId={restoreId === undefined ? undefined : restore.pairedId} restoreProblem={restoreProblem}
            restoreIntent={restoreIntent} matchesRestoreIntent={matchesRestoreIntent} cancelRestore={cancelRestore} />
          : <p className="muted" role="status">正在加载映射与落仓来源…</p>}
  </div>;
}

function useValidation(api: Api, draft: Draft) {
  const [revision, setRevision] = useState(0);
  const [paging, setPaging] = useState<{ draft: Draft; page: number }>();
  const [result, setResult] = useState<{ draft: Draft; revision: number; page: number; value?: Validation; error?: string }>();
  const page = paging?.draft === draft ? paging.page : 1;
  const requested = draft !== emptyDraft || revision > 0;
  useEffect(() => {
    if (!requested) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      const path = page === 1 ? `${endpoints}/validate` : `${endpoints}/validate?allocation_page=${page}`;
      api<Validation>(path, { method: 'POST', body: draft, signal: controller.signal }).then(
        (value) => { if (!controller.signal.aborted) setResult({ draft, revision, page, value }); },
        (error: unknown) => {
          if (!controller.signal.aborted) setResult({ draft, revision, page, error: errorMessage(error) });
        },
      );
    }, 320);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [api, draft, requested, revision, page]);
  const current = result?.draft === draft && result.revision === revision && result.page === page ? result : undefined;
  return {
    ...current, pending: requested && !current, check: () => setRevision((value) => value + 1),
    allocationPage: (next: number) => setPaging({ draft, page: next }),
  };
}

type Drawer = 'yaml' | 'history' | 'validation';
type ConfirmDiscard = ReturnType<typeof useDiscardChanges>;

function RestoreConfirmation({ confirmationRef }: { confirmationRef: Ref<ConfirmDiscard> }) {
  const confirm = useDiscardChanges();
  useImperativeHandle(confirmationRef, () => confirm, [confirm]);
  return null;
}

function useHistoryVersion(api: Api, id: number | undefined, revision: number) {
  const result = useResource<Version>(api, id === undefined ? null : `${endpoints}/versions/${id}`, revision);
  if (result.value !== undefined && result.value?.id !== id) {
    return { ...result, value: undefined, error: '当前范围内没有指定的映射版本' };
  }
  return result;
}

function MappingWorkbench({ api, template, sources, initial, active, canEdit, localDraft, setLocalDraft,
  restoreId, pairedRestoreId, restoreProblem, restoreIntent, matchesRestoreIntent, cancelRestore }: {
  api: Api; template: Template; sources: Source[]; initial?: Version; active: boolean; canEdit: boolean;
  localDraft?: LocalMappingDraft; setLocalDraft: Dispatch<SetStateAction<LocalMappingDraft | undefined>>;
  restoreId?: number; pairedRestoreId?: number; restoreProblem?: string; restoreIntent: string;
  matchesRestoreIntent: (expected: string) => boolean; cancelRestore: (expected?: string) => void;
}) {
  const isCurrentBusiness = useContext(HistoryBusinessActive);
  const [published, setPublished] = useState({ id: initial?.id, draft: initial?.draft ?? emptyDraft });
  const draft = localDraft?.scope === api && localDraft.baseVersion === published.id ? localDraft.draft : published.draft;
  // 合法地址恢复挂载时重新读服务器资源，只承接同一生效版本的本地未提交改动。
  useLayoutEffect(() => {
    setLocalDraft((current) => current && (current.scope !== api || current.baseVersion !== published.id) ? undefined : current);
  }, [api, published.id, setLocalDraft]);

  function setDraft(update: SetStateAction<Draft>) {
    setLocalDraft((current) => {
      const previous = current?.scope === api && current.baseVersion === published.id ? current.draft : published.draft;
      const next = typeof update === 'function' ? update(previous) : update;
      return next === published.draft ? undefined : { scope: api, baseVersion: published.id, draft: next };
    });
  }
  const [drawer, setDrawer] = useState<Drawer>();
  const [mode, setMode] = useState<'binding' | 'join'>('binding');
  const [object, setObject] = useState('');
  const [table, setTable] = useState('');
  const [bindingIndex, setBindingIndex] = useState(-1);
  const [addingDetail, setAddingDetail] = useState(false);
  const [versionId, setVersionId] = useState<number>();
  const [compareId, setCompareId] = useState<number>();
  const [confirmJoin, setConfirmJoin] = useState<{ join: Join; paths: JoinPath[] }>();
  const [historyRevision, setHistoryRevision] = useState(0);
  const [restoring, setRestoring] = useState(false);
  const [restoreError, setRestoreError] = useState<string>();
  const restoreOperation = useRef<AbortController>(null);
  const publishOperation = useRef<AbortController>(null);
  const restoreGeneration = useRef(0);
  const confirmationRef = useRef<ConfirmDiscard>(null);
  const archiveOpen = active && drawer === 'history';
  const restoreOpen = active && restoreId !== undefined;
  const archiveApi = useHistoryRequestApi(api, archiveOpen ? 'archive' : false);
  const restoreApi = useHistoryRequestApi(api, restoreOpen ? restoreIntent : false);
  const revision = mappingHistoryRevision(historyRevision);
  const cancelPendingRestore = useCallback(() => {
    restoreGeneration.current += 1;
    restoreOperation.current?.abort();
    restoreOperation.current = null;
    setRestoring(false);
  }, []);
  const refreshHistory = useCallback(() => {
    cancelPendingRestore();
    setRestoreError(undefined);
    setHistoryRevision((current) => current + 1);
  }, [cancelPendingRestore]);
  useHistoryRecheck(archiveOpen || restoreOpen, refreshHistory, cancelPendingRestore);
  useLayoutEffect(() => cancelPendingRestore, [active, api, canEdit, cancelPendingRestore, restoreIntent,
    versionId, compareId, object, table, bindingIndex, draft, mode, drawer]);
  useLayoutEffect(() => () => { publishOperation.current?.abort(); }, [active, api, canEdit]);
  const archive = useResource<VersionSummary[]>(archiveApi, archiveOpen ? `${endpoints}/versions` : null, revision);
  const currentVersionId = versionId ?? archive.value?.[0]?.id;
  const record = useHistoryVersion(archiveApi, archiveOpen ? currentVersionId : undefined, revision);
  const compare = useHistoryVersion(archiveApi, archiveOpen && compareId !== currentVersionId ? compareId : undefined, revision);
  const requestedRestore = useHistoryVersion(restoreApi, restoreOpen ? restoreId : undefined, revision);
  const pairedRestore = useHistoryVersion(restoreApi, restoreOpen ? pairedRestoreId : undefined, revision);
  const mayRestore = useMappingRestoreAccess(archiveOpen ? archiveApi : restoreApi,
    canEdit && (archiveOpen || restoreOpen), historyRevision);
  const check = useValidation(api, draft);
  const sourceColumns = useSourceColumns(api, sources, draft.bindings);
  const save = useMutation();
  const editable = canEdit && !save.pending && !restoring;
  const selected = template.objects.find((item) => item.code === object);
  const siblings = draft.bindings.filter((item) => item.object === object);
  const focused = draft.bindings[bindingIndex];
  const binding = (focused?.object === object ? focused : undefined)
    ?? siblings.find((item) => item.source.table_name === table)
    ?? siblings.find((item) => item.kind !== 'detail');
  const activeBinding = binding?.source.table_name === table ? binding : undefined;
  const boundSource = sources.find((item) => item.table_name === binding?.source.table_name);
  const discriminator = object === 'contracts' ? 'contract_type' : object === 'work_orders' ? 'production_mode' : undefined;
  const currentPaths = template.paths.filter((path) => draft.enabled_paths.includes(path.code)
    && (object === 'contracts' ? path.code === 'direct' || path.code === 'framework'
      : path.code === 'make_to_order' || path.code === 'merged'));
  const singlePath = discriminator && binding?.kind === 'main' && !binding.fields[discriminator]
    && currentPaths.length === 1 && !draft.path_values?.[currentPaths[0].code] ? currentPaths[0] : undefined;
  const status = check.pending ? '校验中' : check.error ? '校验暂不可用' : check.value?.valid ? '校验通过'
    : check.value ? '待修正' : '待校验';
  const requestError = restoreProblem ?? restoreError ?? requestedRestore.error ?? pairedRestore.error;
  const restoreCandidate = mayRestore && !restoring && !requestError
    && (pairedRestoreId === undefined || pairedRestore.value) ? requestedRestore.value : undefined;

  async function applyVerifiedRestore(id: number, pairedId: number | undefined, controller: AbortController, generation: number) {
    const signal = controller.signal;
    const isCurrent = () => (isCurrentBusiness?.() ?? active) && generation === restoreGeneration.current
      && !signal.aborted && matchesRestoreIntent(restoreIntent);
    if (!isCurrent()) return;
    setRestoring(true);
    setRestoreError(undefined);
    try {
      const ids = pairedId === undefined ? [id] : [id, pairedId];
      const checked = await Promise.all(ids.map((version) => api<Version>(`${endpoints}/versions/${version}`, { signal })));
      if (!isCurrent()) return;
      if (checked.some((version, index) => version?.id !== ids[index])) {
        throw new ApiError(404, '当前范围内没有指定的映射版本');
      }
      const profile = await api<Profile>('/auth/me', { signal });
      if (!isCurrent()) return;
      if (!canRestoreMapping(profile)) throw new ApiError(403, '当前账号无权恢复映射草稿');
      setDraft(checked[0].draft);
      setMode('binding');
      chooseObject('');
      setDrawer(undefined);
      cancelRestore(restoreIntent);
    } catch (error) {
      if (!isCurrent()) return;
      controller.abort();
      setRestoreError(errorMessage(error));
      setHistoryRevision((current) => current + 1);
    } finally {
      if (restoreOperation.current === controller) {
        restoreOperation.current = null;
        setRestoring(false);
      }
    }
  }

  function restoreDraft(id: number, pairedId?: number) {
    const confirm = confirmationRef.current;
    if (!(isCurrentBusiness?.() ?? active) || !editable || !mayRestore || restoreOperation.current || !confirm) return;
    const controller = new AbortController();
    const generation = ++restoreGeneration.current;
    restoreOperation.current = controller;
    confirm(draft !== published.draft, () => {
      void applyVerifiedRestore(id, pairedId, controller, generation);
    }, () => {
      if (restoreOperation.current === controller) cancelPendingRestore();
    });
  }

  function chooseObject(code: string) {
    const index = draft.bindings.findIndex((item) => item.object === code && item.kind !== 'detail');
    setObject(code);
    setAddingDetail(false);
    setBindingIndex(index);
    setTable(draft.bindings[index]?.source.table_name ?? '');
  }

  function chooseTable(name: string) {
    setTable(name);
    if (name !== table && name !== binding?.source.table_name) {
      const index = draft.bindings.findIndex((item) => item.object === object && item.source.table_name === name);
      if (index !== -1) setBindingIndex(index);
    }
  }

  function chooseBinding(item: Binding) {
    setBindingIndex(draft.bindings.indexOf(item));
    setTable(item.source.table_name);
    setAddingDetail(false);
  }

  function switchMode(next: typeof mode) {
    if (next === mode) return;
    cancelPendingRestore();
    setMode(next);
  }

  function withBindings(current: Draft, bindings: Binding[]) {
    const used = new Set(bindings.map((item) => item.source.table_name));
    return {
      ...current,
      bindings,
      joins: current.joins.filter((join) => used.has(join.from_table) && used.has(join.to_table)),
    };
  }

  function bindTable(code: string, name: string) {
    const item = template.objects.find((entry) => entry.code === code);
    if (!editable || !item || (item.kind === 'bridge' && !draft.enabled_paths.includes('merged'))) return;
    const adding = addingDetail && code === object && item.supports_detail;
    const currentBinding = code === object ? binding
      : draft.bindings.find((entry) => entry.object === code && entry.kind !== 'detail');
    const target = adding ? undefined : currentBinding;
    setObject(code);
    if (target?.source.table_name === name) {
      chooseBinding(target);
      return;
    }
    const kind = target?.kind ?? (adding ? 'detail' : item.kind ?? 'main');
    const next: Binding = { object: code, source: { table_name: name }, kind, fields: {} };
    setDraft((current) => withBindings(current, target
      ? current.bindings.map((entry) => entry === target ? next : entry)
      : [...current.bindings, next]));
    setTable(name);
    setBindingIndex(target ? draft.bindings.indexOf(target) : draft.bindings.length);
    setAddingDetail(false);
  }

  function updateBinding(target: Binding, update: (item: Binding) => Binding) {
    if (!editable) return;
    setDraft((current) => ({
      ...current,
      bindings: current.bindings.map((item) => item === target ? update(item) : item),
    }));
  }

  function linkKeys(join: Join, replace?: string) {
    if (!editable) return;
    setDraft((current) => ({
      ...current, joins: [
        ...current.joins.filter((item) => ![replace, joinId(join)].includes(joinId(item))),
        { ...join, path: join.path ?? null },
      ],
    }));
  }

  function connectKeys(join: Join) {
    if (!editable) return;
    const exact = sourceColumns.standardPaths(join);
    const paths = [
      ...exact.filter((path) => draft.enabled_paths.includes(path)),
      ...exact.filter((path) => !draft.enabled_paths.includes(path)),
    ];
    if (paths.length) setConfirmJoin({ join, paths });
    else if (sourceColumns.canJoinAll(join)) linkKeys(join);
  }

  function removeJoin(id: string) {
    if (!editable) return;
    setDraft((current) => ({ ...current, joins: current.joins.filter((join) => joinId(join) !== id) }));
  }

  function togglePath(path: PathCode) {
    setDraft((current) => ({
      ...current, enabled_paths: current.enabled_paths.includes(path)
        ? current.enabled_paths.filter((item) => item !== path) : [...current.enabled_paths, path],
    }));
  }

  function publish() {
    if (!(isCurrentBusiness?.() ?? active) || !editable || publishOperation.current) return;
    const controller = new AbortController();
    publishOperation.current = controller;
    void save.run(async () => {
      const { signal } = controller;
      const version = await api<Version>(`${endpoints}/versions`, { method: 'POST', body: draft, signal });
      signal.throwIfAborted();
      setPublished({ id: version.id, draft });
      setLocalDraft((current) => current?.draft === draft ? undefined : current);
    }, '映射已保存并生效').finally(() => {
      if (publishOperation.current === controller) publishOperation.current = null;
    });
  }

  return <>
    {active && mayRestore && <RestoreConfirmation confirmationRef={confirmationRef}
      key={JSON.stringify([historyRevision, restoreIntent, versionId, compareId, object, table, bindingIndex, mode, drawer])} />}
    {(restoreOpen || restoreProblem) && <section className="panel mapping-editor" aria-label="恢复历史映射">
      <Feedback error={requestError} />
      {(restoreOpen && (requestedRestore.pending || (pairedRestoreId !== undefined && pairedRestore.pending) || restoring))
        && <p role="status">正在读取历史映射…</p>}
      {restoreCandidate && <p>版本 {restoreCandidate.id} 将载入编辑草稿。</p>}
      <div className="mapping-actions">
        {restoreCandidate && <Button variant="primary" disabled={!editable}
          onClick={() => restoreDraft(restoreCandidate.id, pairedRestoreId)}>恢复为草稿</Button>}
        <Button onClick={() => { cancelPendingRestore(); setRestoreError(undefined); cancelRestore(); }}>取消恢复</Button>
      </div>
    </section>}
    <div className="panel mapping-paths">
      <fieldset>
        <legend>业务路径</legend>
        <div className="mapping-actions">{template.paths.map((path) => <label key={path.code}>
          <input type="checkbox" checked={draft.enabled_paths.includes(path.code)} disabled={!editable}
            onChange={() => togglePath(path.code)} /><span>{path.name}</span>
        </label>)}</div>
      </fieldset>
      {draft.enabled_paths.length > 0 && <details>
        <summary>台账路径取值</summary>
        <div className="mapping-field-grid">{template.paths.filter((path) => draft.enabled_paths.includes(path.code))
          .map((path) => <Field key={path.code} label={`${path.name}的台账值`}>
            <input disabled={!editable} maxLength={128} value={draft.path_values?.[path.code] ?? ''}
              placeholder={path.code} onChange={(event) => {
                const value = event.target.value;
                setDraft((current) => {
                  const pathValues = { ...current.path_values };
                  if (value) pathValues[path.code] = value;
                  else delete pathValues[path.code];
                  return { ...current, path_values: pathValues };
                });
              }} />
          </Field>)}</div>
      </details>}
    </div>
    <section className="panel mapping-surface" aria-label="映射配置">
      <div className="mapping-toolbar">
        <div className="mapping-actions" aria-label="画布工具">
          <Button aria-pressed={mode === 'binding'} onClick={() => switchMode('binding')}>表与字段</Button>
          <Button aria-pressed={mode === 'join'} onClick={() => switchMode('join')}><Link2 size={15} aria-hidden="true" />对单键</Button>
        </div>
        <div className="mapping-actions">
          <Button onClick={() => {
            refreshHistory();
            setVersionId(undefined);
            setCompareId(undefined);
            setDrawer('history');
          }}><History size={15} aria-hidden="true" />生效记录</Button>
          <Button onClick={() => { cancelPendingRestore(); setDrawer('yaml'); }}><FileCode2 size={15} aria-hidden="true" />YAML 预览</Button>
        </div>
      </div>
      {mode === 'binding' && <div className="mapping-column-headings">
        <h2>业务对象</h2><h2>落仓表 / Excel</h2>
      </div>}
      {sources.length ? <Suspense fallback={<p className="mapping-editor" role="status">正在打开画布…</p>}><MappingCanvas
        objects={template.objects} sources={sources} sourceColumns={sourceColumns} draft={draft} mode={mode} editable={editable}
        object={object} table={table} activeBinding={addingDetail ? undefined : activeBinding}
        onObject={chooseObject} onTable={chooseTable} onBind={bindTable}
        onField={(target, field, column) => updateBinding(target, (item) => ({
          ...item, fields: { ...item.fields, [field]: column },
          declared_path: field === discriminator ? undefined : item.declared_path,
        }))}
        onJoin={connectKeys} onRemoveJoin={removeJoin}
      /></Suspense> : <p className="mapping-editor">当前工作空间还没有落仓表。前往<Link to="/data/sources">数据源与落仓</Link>导入台账。</p>}
      {mode === 'binding' && selected &&
        (selected.kind !== 'bridge' || draft.enabled_paths.includes('merged') || siblings.length > 0) &&
        <BindingEditor object={selected} binding={binding} siblings={siblings} source={boundSource}
          sources={sources} columns={binding && sourceColumns.forBinding(binding.source)}
          addingDetail={addingDetail} editable={editable}
          singlePathLabel={singlePath?.name} declared={!!singlePath && binding?.declared_path === singlePath.code}
          onDeclaration={(checked) => {
            if (binding && singlePath) updateBinding(binding, (item) => ({
              ...item, declared_path: checked ? singlePath.code : undefined,
            }));
          }}
          onBind={(name) => bindTable(selected.code, name)} onChoose={chooseBinding}
          onDetail={() => { setAddingDetail(true); setTable(''); setBindingIndex(-1); }}
          onCancelDetail={() => chooseObject(object)}
          onSource={(batchId) => {
            if (!binding) return;
            const batch = boundSource && fileBatches(boundSource).find((item) => item.batch_id === batchId);
            updateBinding(binding, (item) => ({ ...item, declared_path: undefined, source: {
              table_name: item.source.table_name,
              ...(batch ? { batch_id: batch.batch_id, ...(batch.sheet_name ? { sheet_name: batch.sheet_name } : {}) } : {}),
            } }));
          }}
          onFields={(fields) => {
            if (binding) updateBinding(binding, (item) => ({
              ...item, fields, declared_path: discriminator && fields[discriminator] ? undefined : item.declared_path,
            }));
          }}
          onRemove={() => {
            setDraft((current) => withBindings(current, current.bindings.filter((item) => item !== binding)));
            setTable('');
            setBindingIndex(-1);
          }} />}
      {mode === 'join' && <JoinEditor draft={draft} sources={sources} sourceColumns={sourceColumns}
        editable={editable} onSave={linkKeys} onRemove={removeJoin} />}
      <footer className="mapping-status">
        <div className="mapping-actions" role="status">
          <span>覆盖率 <strong>{check.value
            ? `${check.value.coverage.mapped} / ${check.value.coverage.required}` : '—'}</strong></span>
          <span className={`mapping-check ${check.value?.valid ? 'mapping-check-ok' : ''}`}>
            {check.value?.valid && <CheckCircle2 size={15} aria-hidden="true" />}{status}
          </span>
          {draft !== published.draft && <span className="muted">有未保存的改动</span>}
        </div>
        <div className="mapping-actions">
          <Button onClick={() => {
            cancelPendingRestore();
            setDrawer('validation');
            if (!check.value && !check.pending) check.check();
          }}>校验详情</Button>
          {canEdit && <Button variant="primary" disabled={!editable || !check.value?.valid || draft === published.draft}
            onClick={publish}>{save.pending ? '正在保存…' : '保存并生效'}</Button>}
        </div>
      </footer>
    </section>
    {confirmJoin && <ConfirmJoin join={confirmJoin.join} choices={confirmJoin.paths}
      allowAll={sourceColumns.canJoinAll(confirmJoin.join)}
      onConfirm={(join) => { linkKeys(join); setConfirmJoin(undefined); }}
      onDismiss={() => setConfirmJoin(undefined)} />}
    <Feedback {...save.result} />
    {active && drawer && <MappingDrawer mode={drawer} check={check} archive={archive} versionId={currentVersionId}
      onVersion={(id) => {
        refreshHistory();
        setVersionId(id);
        if (id === compareId) setCompareId(undefined);
      }} record={record} compareId={compareId} compare={compare} onCompare={(id) => {
        refreshHistory();
        setCompareId(id);
      }} onRefresh={refreshHistory} restoring={restoring} restoreError={restoreError}
      onRestore={editable && mayRestore ? restoreDraft : undefined}
      onClose={() => { cancelPendingRestore(); setDrawer(undefined); }} />}
  </>;
}

function MappingDrawer({ mode, check, archive, versionId, onVersion, record, compareId, compare, onCompare,
  onRefresh, restoring, restoreError, onRestore, onClose }: {
  mode: Drawer; check: ReturnType<typeof useValidation>; archive: ReturnType<typeof useResource<VersionSummary[]>>;
  versionId?: number; onVersion: (id: number) => void; record: ReturnType<typeof useHistoryVersion>;
  compareId?: number; compare: ReturnType<typeof useHistoryVersion>;
  onCompare: (id?: number) => void; onRefresh: () => void; restoring: boolean; restoreError?: string;
  onRestore?: (id: number, pairedId?: number) => void; onClose: () => void;
}) {
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => { close.current?.focus(); }, []);
  const heading = { yaml: 'YAML 预览', history: '生效记录', validation: '校验详情' }[mode];
  const value = check.value;
  const versions = archive.value ?? [];
  const comparing = compareId !== undefined && compareId !== versionId;
  const historyError = archive.error ?? record.error ?? (comparing ? compare.error : undefined);
  const shown = !restoring && !historyError && versions.length > 0 && (!comparing || compare.value)
    ? record.value : undefined;
  return <WorkbenchDrawer title={heading} size={mode === 'validation' ? 'detail' : 'compare'} onDismiss={onClose} hideClose>
    <div className="mapping-toolbar">
      <Button ref={close} onClick={onClose} aria-label={`关闭${heading}`}><X size={17} aria-hidden="true" /></Button>
    </div>
    <div className="mapping-sheet-body">
      {mode === 'history' && <>
        <Button onClick={onRefresh}>刷新记录</Button>
        <Feedback error={restoreError ?? historyError} />
        {(archive.pending || (versionId !== undefined && record.pending) || (comparing && compare.pending) || restoring)
          && <p role="status" className="muted">正在读取生效记录…</p>}
        {versions.length > 0 ? <>
          <Field label="选择生效记录"><select value={versionId} onChange={(event) => onVersion(Number(event.target.value))}>
            {versionId !== undefined && !versions.some((version) => version.id === versionId)
              && <option value={versionId}>所选版本不可用</option>}
            {versions.map((version, index) => <option key={version.id} value={version.id}>
              {historyDate(version.created_at)} · 记录 {version.id}{index === 0 ? ' · 当前生效' : ''}
            </option>)}
          </select></Field>
          <Field label="选择对比版本"><select value={compareId ?? ''} onChange={(event) => onCompare(historyNumber(event.target.value))}>
            <option value="">查看单份记录</option>
            {comparing && !versions.some((version) => version.id === compareId)
              && <option value={compareId}>所选对比版本不可用</option>}
            {versions.filter((version) => version.id !== versionId).map((version) =>
              <option key={version.id} value={version.id}>版本 {version.id}</option>)}
          </select></Field>
          {shown && !comparing && <pre tabIndex={0}>{shown.yaml}</pre>}
          {shown && comparing && compare.value && <Suspense fallback={<p role="status">正在加载版本对比…</p>}>
            <ChangeDiff before={shown.yaml} after={compare.value.yaml}
              beforeTitle={`版本 ${shown.id}`} afterTitle={`版本 ${compare.value.id}`} />
          </Suspense>}
          {shown && onRestore && <Button onClick={() => onRestore(shown.id, comparing ? compareId : undefined)}>恢复为草稿</Button>}
        </> : !archive.pending && !archive.error && <p className="muted">尚未保存生效记录。</p>}
      </>}
      {mode !== 'history' && <>
        <Feedback error={check.error} />
        {check.pending && <p role="status">正在校验落仓表与对单键…</p>}
        {!check.pending && !value && (!check.error && mode === 'yaml'
          ? <p className="muted">选择业务路径或绑定落仓表后生成预览。</p>
          : <Button onClick={check.check}>重新校验</Button>)}
      </>}
      {mode === 'yaml' && value && <pre tabIndex={0}>{value.yaml}</pre>}
      {mode === 'validation' && value && <>
        {value.issues.length ? <ul className="mapping-issues">
          {value.issues.map((issue, index) => <li key={index}>{issue.message}</li>)}
        </ul> : <p className="mapping-check-ok">校验通过</p>}
        {(value.allocation_count > 0 || value.allocation_page > 1) &&
          <AllocationTable value={value} onPage={check.allocationPage} />}
        <Button onClick={check.check}>重新校验</Button>
      </>}
    </div>
  </WorkbenchDrawer>;
}

function AllocationTable({ value, onPage }: { value: Validation; onPage: (page: number) => void }) {
  const { allocation_page: page, allocation_page_size: size, allocation_count: count } = value;
  return <div className="mapping-allocations">
    <h3>合产分配</h3>
    <BusinessTable id="allocations" rows={value.allocation_preview} rowKey="work_order_no"
      remote={{ page, size, total: count, fixedSize: true, onPage }} empty="本页暂无工单" columns={[
      { title: '工单', dataIndex: 'work_order_no', copyable: true },
      { title: '完工数量', dataIndex: 'completed_quantity', align: 'right' },
      { title: '已分配订单', key: 'allocations', render: (_, work) => work.allocations.length
        ? <ul>{work.allocations.map((allocation) => <li key={allocation.sales_order_no}>
          {allocation.sales_order_no} · {allocation.allocated_quantity}
        </li>)}</ul> : '—' },
      { title: '待分配', dataIndex: 'unallocated_quantity', align: 'right', render: (_, work) =>
        <span className={Number(work.unallocated_quantity) > 0 ? 'mapping-pending' : ''}>{work.unallocated_quantity}</span> },
    ]} />
  </div>;
}
