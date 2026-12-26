import { WorkbenchDrawer, useDiscardChanges } from '../../../components/WorkbenchDrawer';
import { BusinessTable } from '../../../components/BusinessTable';
import { CheckCircle2, FileCode2, History, Link2, X } from 'lucide-react';
import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, Field } from '../../../components/Controls';
import { errorMessage, type Api } from '../../../lib/api';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { useMutation, useResource } from '../../../lib/use-resource';
import { historyNumber, historyQuery } from '../../history/api';
import { BindingEditor, ConfirmJoin, JoinEditor } from './MappingEditors';
import {
  emptyDraft, endpoints, fileBatches, joinId, type Binding, type Draft, type Join, type JoinPath, type PathCode,
  type Source, type Template, type Validation, type Version, type VersionSummary,
} from './types';
import { useSourceColumns } from './use-source-columns';
import './mapping.css';

const MappingCanvas = lazy(() => import('./MappingCanvas'));
const ChangeDiff = lazy(async () => ({ default: (await import('../../../components/diff/ChangeDiff')).ChangeDiff }));

export function MappingPage({ api, hasWorkspace, canEdit }: {
  api: Api; hasWorkspace: boolean; canEdit: boolean;
}) {
  const [retry, setRetry] = useState(0);
  const templates = useResource<Template>(api, hasWorkspace ? `${endpoints}/templates` : null, retry);
  const sources = useResource<Source[]>(api, hasWorkspace ? `${endpoints}/sources` : null, retry);
  const history = useResource<VersionSummary[]>(api, hasWorkspace ? `${endpoints}/versions` : null, retry);
  const latest = history.value?.[0];
  const active = useResource<Version>(api, latest ? `${endpoints}/versions/${latest.id}` : null, retry);
  const [search, updateSearch] = useOptionalSearch();
  const restoreId = hasWorkspace && canEdit ? historyNumber(search.get(historyQuery('restore'))) : undefined;
  const restore = useResource<Version>(api, restoreId ? `${endpoints}/versions/${restoreId}` : null, retry);
  const error = templates.error ?? sources.error ?? history.error ?? active.error;

  return <div className="page-stack mapping-page">
    <div className="page-heading"><h1>对象与表映射</h1></div>
    {!hasWorkspace ? <section className="panel empty-panel">请先选择企业工作空间。</section>
      : error ? <section className="panel mapping-editor"><Feedback error={error} />
        <Button onClick={() => setRetry(retry + 1)}>重新加载</Button></section>
        : templates.value && sources.value && history.value && (!latest || active.value)
          ? <MappingWorkbench api={api} template={templates.value} sources={sources.value}
            initial={active.value} history={history.value} canEdit={canEdit}
            requestedRestore={restoreId ? restore : undefined}
            cancelRestore={() => updateSearch(historyQuery('restore'))} />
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

function MappingWorkbench({ api, template, sources, initial, history, canEdit, requestedRestore, cancelRestore }: {
  api: Api; template: Template; sources: Source[]; initial?: Version; history: VersionSummary[]; canEdit: boolean;
  requestedRestore?: ReturnType<typeof useResource<Version>>; cancelRestore: () => void;
}) {
  const [draft, setDraft] = useState(initial?.draft ?? emptyDraft);
  const [published, setPublished] = useState(initial?.draft ?? emptyDraft);
  const [versions, setVersions] = useState(history);
  const [drawer, setDrawer] = useState<Drawer>();
  const [mode, setMode] = useState<'binding' | 'join'>('binding');
  const [object, setObject] = useState('');
  const [table, setTable] = useState('');
  const [bindingIndex, setBindingIndex] = useState(-1);
  const [addingDetail, setAddingDetail] = useState(false);
  const [versionId, setVersionId] = useState<number>();
  const [compareId, setCompareId] = useState<number>();
  const [confirmJoin, setConfirmJoin] = useState<{ join: Join; paths: JoinPath[] }>();
  const record = useResource<Version>(api, drawer === 'history' && versionId ? `${endpoints}/versions/${versionId}` : null);
  const compare = useResource<Version>(api, drawer === 'history' && compareId && compareId !== versionId
    ? `${endpoints}/versions/${compareId}` : null);
  const check = useValidation(api, draft);
  const sourceColumns = useSourceColumns(api, sources, draft.bindings);
  const save = useMutation();
  const discard = useDiscardChanges();
  const editable = canEdit && !save.pending;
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
  const restoreCandidate = requestedRestore?.value;

  function restoreDraft(version: Version) {
    if (!editable) return;
    discard(draft !== published, () => {
      setDraft(version.draft);
      setMode('binding');
      chooseObject('');
      setDrawer(undefined);
      cancelRestore();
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
    void save.run(async () => {
      const version = await api<Version>(`${endpoints}/versions`, { method: 'POST', body: draft });
      setVersions((current) => [version, ...current]);
      setPublished(draft);
      setVersionId(version.id);
    }, '映射已保存并生效');
  }

  return <>
    {requestedRestore && <section className="panel mapping-editor" aria-label="恢复历史映射">
      <Feedback error={requestedRestore.error} />
      {requestedRestore.pending && <p role="status">正在读取历史映射…</p>}
      {restoreCandidate && <p>版本 {restoreCandidate.id} 将载入编辑草稿。</p>}
      <div className="mapping-actions">
        {restoreCandidate && <Button variant="primary" disabled={!editable}
          onClick={() => restoreDraft(restoreCandidate)}>恢复为草稿</Button>}
        <Button onClick={cancelRestore}>取消恢复</Button>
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
          <Button aria-pressed={mode === 'binding'} onClick={() => setMode('binding')}>表与字段</Button>
          <Button aria-pressed={mode === 'join'} onClick={() => setMode('join')}><Link2 size={15} aria-hidden="true" />对单键</Button>
        </div>
        <div className="mapping-actions">
          <Button onClick={() => {
            setVersionId(versions[0]?.id);
            setCompareId(undefined);
            setDrawer('history');
          }}><History size={15} aria-hidden="true" />生效记录</Button>
          <Button onClick={() => setDrawer('yaml')}><FileCode2 size={15} aria-hidden="true" />YAML 预览</Button>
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
          {draft !== published && <span className="muted">有未保存的改动</span>}
        </div>
        <div className="mapping-actions">
          <Button onClick={() => {
            setDrawer('validation');
            if (!check.value && !check.pending) check.check();
          }}>校验详情</Button>
          {canEdit && <Button variant="primary" disabled={!editable || !check.value?.valid || draft === published}
            onClick={publish}>{save.pending ? '正在保存…' : '保存并生效'}</Button>}
        </div>
      </footer>
    </section>
    {confirmJoin && <ConfirmJoin join={confirmJoin.join} choices={confirmJoin.paths}
      allowAll={sourceColumns.canJoinAll(confirmJoin.join)}
      onConfirm={(join) => { linkKeys(join); setConfirmJoin(undefined); }}
      onDismiss={() => setConfirmJoin(undefined)} />}
    <Feedback {...save.result} />
    {drawer && <MappingDrawer mode={drawer} check={check} versions={versions} versionId={versionId}
      onVersion={(id) => {
        setVersionId(id);
        if (id === compareId) setCompareId(undefined);
      }} record={record} compareId={compareId} compare={compare} onCompare={setCompareId}
      onRestore={editable ? restoreDraft : undefined} onClose={() => setDrawer(undefined)} />}
  </>;
}

function MappingDrawer({ mode, check, versions, versionId, onVersion, record, compareId, compare, onCompare, onRestore, onClose }: {
  mode: Drawer; check: ReturnType<typeof useValidation>; versions: VersionSummary[];
  versionId?: number; onVersion: (id: number) => void; record: { value?: Version; error?: string };
  compareId?: number; compare: ReturnType<typeof useResource<Version>>;
  onCompare: (id?: number) => void; onRestore?: (version: Version) => void;
  onClose: () => void;
}) {
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => { close.current?.focus(); }, []);
  const heading = { yaml: 'YAML 预览', history: '生效记录', validation: '校验详情' }[mode];
  const value = check.value;
  return <WorkbenchDrawer title={heading} size={mode === 'validation' ? 'detail' : 'compare'} onDismiss={onClose} hideClose>
    <div className="mapping-toolbar">
      <Button ref={close} onClick={onClose} aria-label={`关闭${heading}`}><X size={17} aria-hidden="true" /></Button>
    </div>
    <div className="mapping-sheet-body">
      {mode === 'history' && (versions.length ? <>
        <Field label="选择生效记录"><select value={versionId} onChange={(event) => onVersion(Number(event.target.value))}>
          {versions.map((version, index) => <option key={version.id} value={version.id}>
            {new Date(version.created_at).toLocaleString('zh-CN')} · 记录 {version.id}{index === 0 ? ' · 当前生效' : ''}
          </option>)}
        </select></Field>
        <Feedback error={record.error} />
        <Field label="选择对比版本"><select value={compareId ?? ''} onChange={(event) => onCompare(historyNumber(event.target.value))}>
          <option value="">查看单份记录</option>
          {versions.filter((version) => version.id !== versionId).map((version) =>
            <option key={version.id} value={version.id}>版本 {version.id}</option>)}
        </select></Field>
        <Feedback error={compare.error} />
        {record.value && (!compareId || compareId === versionId) && <pre tabIndex={0}>{record.value.yaml}</pre>}
        {record.value && compare.value && <Suspense fallback={<p role="status">正在加载版本对比…</p>}>
          <ChangeDiff before={record.value.yaml} after={compare.value.yaml}
            beforeTitle={`版本 ${record.value.id}`} afterTitle={`版本 ${compare.value.id}`} />
        </Suspense>}
        {((!record.value && !record.error) || (compareId !== undefined && compareId !== versionId && compare.pending)) &&
          <p role="status" className="muted">正在读取生效记录…</p>}
        {record.value && onRestore && <Button onClick={() => onRestore(record.value!)}>恢复为草稿</Button>}
      </> : <p className="muted">尚未保存生效记录。</p>)}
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
