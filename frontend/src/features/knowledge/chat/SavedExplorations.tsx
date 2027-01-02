import { useCallback, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { useHistoryRecheck } from '../../history/use-history-recheck';
import {
  assetsPath, hasObservationDetails, observationsPath, post, workspaceUrl,
  type Asset, type Entry, type EntryDetail, type ObservationPage, type Page, type Result,
} from './exploration-api';

const statusNames: Record<string, string> = {
  active: '启用', disabled: '停用', pending: '待启用', returned: '已退回', declined: '未启用', deferred: '仅供历史查阅',
};
const deferredNotice = '此路径仅保留历史记录，无法继续使用。';
const pageSize = 10;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const observations: Record<string, string> = {
  ok: '查证完成', partial: '部分已核实', reauthorize: '待重新授权', missing: '缺少依据',
  changed: '事实已更新', restricted: '当前范围受限', timeout: '查证超时',
};

function historicalMonitor(item: Asset) {
  return item.kind === 'monitor' && item.status === 'deferred';
}

function observationStatus(status: string, historyOnly: boolean) {
  if (Object.hasOwn(observations, status)) return observations[status];
  return historyOnly ? '状态未知' : status;
}

function calendarEdge(value: string, end = false) {
  if (!datePattern.test(value)) return undefined;
  const time = new Date(value + (end ? 'T23:59:59.999+08:00' : 'T00:00:00+08:00'));
  return Number.isFinite(time.getTime()) ? time.toISOString() : undefined;
}

function positive(raw: string | null) {
  const value = Number(raw);
  return Number.isSafeInteger(value) && value > 0 ? value : undefined;
}

export function SavedExplorations({ api, workspace, revision, detail, onDetail, onRun }: {
  api: Api; workspace?: number; revision: number;
  detail?: number; onDetail: (id?: number) => void; onRun: (result: Result, assetId: number) => void;
}) {
  const [route, setRoute] = useSearchParams();
  function change(values: Record<string, string | undefined>) {
    setRoute((value) => {
      const next = new URLSearchParams(value);
      for (const [key, item] of Object.entries(values)) {
        if (item) next.set('explore.' + key, item);
        else next.delete('explore.' + key);
      }
      return next;
    }, { replace: true });
  }
  const active = Object.fromEntries(['q', 'status', 'from', 'to'].map((key) => [key, route.get('explore.' + key) ?? '']));
  const [filter, setFilter] = useState(active);
  const offset = positive(route.get('explore.offset')) ?? 0;
  const [refresh, setRefresh] = useState(0);
  const [edit, setEdit] = useState<Asset>();
  const [observe, setObserve] = useState<number>();
  const history = positive(route.get('explore.history'));
  const [pending, setPending] = useState<number>();
  const [error, setError] = useState('');
  const controller = useRef<AbortController>(null);
  useLayoutEffect(() => () => controller.current?.abort(), [api, workspace]);
  const recheck = useCallback(() => setRefresh((value) => value + 1), []);
  useHistoryRecheck(true, recheck);
  const entries = Object.entries(active).flatMap(([key, value]) => {
    const parameter = key === 'from' || key === 'to' ? calendarEdge(value, key === 'to') : value;
    return parameter ? [[key, parameter]] : [];
  });
  const query = new URLSearchParams([...entries, ['offset', String(offset)], ['limit', String(pageSize)]]);
  const currentRevision = revision + refresh;
  const list = useResource<Page<Asset>>(api, assetsPath + '?' + query, currentRevision);
  const visible = list.error ? undefined : list.value?.items;
  const observed = visible?.find((row) => row.id === observe && row.kind === 'monitor');
  const editing = visible?.some((row) => row.id === edit?.id && row.kind === 'monitor' && !historicalMonitor(row));

  function apply(event: FormEvent) {
    event.preventDefault();
    change({ ...filter, offset: undefined });
  }

  function run(id: number) {
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    setPending(id);
    setError('');
    void post<Result>(api, `${assetsPath}/${id}/run`, {}, request.signal).then((result) => {
      if (request.signal.aborted) return;
      onRun(result, id);
      setRefresh((value) => value + 1);
    }).catch((cause: unknown) => {
      if (request.signal.aborted) return;
      setError(errorMessage(cause));
      if (cause instanceof ApiError && [401, 403, 404, 409].includes(cause.status)) setRefresh((value) => value + 1);
    }).finally(() => {
      if (controller.current !== request) return;
      controller.current = null;
      if (!request.signal.aborted) setPending(undefined);
    });
  }

  return <Panel title="已保存路径">
    <form onSubmit={apply} className="exploration-filters">
      <Field label="名称"><input value={filter.q} onChange={(event) => setFilter({ ...filter, q: event.target.value })} /></Field>
      <Field label="状态"><select value={filter.status} onChange={(event) => setFilter({ ...filter, status: event.target.value })}>
        <option value="">全部</option>
        {Object.entries(statusNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
      </select></Field>
      <Field label="更新起日"><input type="date" value={filter.from}
        onChange={(event) => setFilter({ ...filter, from: event.target.value })} /></Field>
      <Field label="更新止日"><input type="date" min={filter.from} value={filter.to}
        onChange={(event) => setFilter({ ...filter, to: event.target.value })} /></Field>
      <Button type="submit">筛选</Button>
    </form>
    {error && <Feedback error={error} />}
    <ResourceState state={list}>{(value) => <>
      {value.items.length ? <ul className="exploration-assets">{value.items.map((item) => historicalMonitor(item)
        ? <li key={item.id}>
          <span>历史监控 · {statusNames.deferred}</span>
          <div className="knowledge-actions"><Button onClick={() => setObserve(item.id)}>运行历史</Button></div>
        </li>
        : <li key={item.id}>
        <span>{item.title} · {item.kind === 'guide' ? '指导书' : '监控卡片'} · {statusNames[item.status] ?? item.status}</span>
        {item.last_run_at && <span>最近查证 <time dateTime={item.last_run_at}>
          {new Date(item.last_run_at).toLocaleString('zh-CN')}</time>
          {item.last_run_status && ' · ' + (observations[item.last_run_status] ?? item.last_run_status)}
        </span>}
        {item.kind === 'monitor' && item.daily && <span>已委托每日查证</span>}
        {item.kind === 'monitor' && item.authorization_expires_at && <span>
          授权截止 <time dateTime={item.authorization_expires_at}>
            {new Date(item.authorization_expires_at).toLocaleString('zh-CN')}
          </time>
        </span>}
        <div className="knowledge-actions">
          {item.kind === 'monitor' && <>
            {item.status === 'active' && <Button disabled={pending !== undefined} onClick={() => run(item.id)}>
              {pending === item.id ? '查证中…' : '重新查证'}</Button>}
            <Button onClick={() => setEdit(item)}>编辑</Button>
            <Button onClick={() => setObserve(item.id)}>运行结果</Button>
          </>}
          {item.guide_id && item.status !== 'deferred' && <Link to={workspaceUrl('/knowledge/rule-assets', workspace, {
            ruleTab: 'guide', asset: String(item.guide_id),
          })}>指导书详情</Link>}
          {item.kind === 'guide' && <Button onClick={() => onDetail(item.id)}>查证资产详情</Button>}
          <Button onClick={() => change({ history: String(item.id) })}>历史</Button>
        </div>
      </li>)}</ul> : <p className="muted">当前筛选下没有保存的查证路径。</p>}
      <Pager offset={offset} total={value.total} change={(next) => change({ offset: next ? String(next) : undefined })} />
    </>}</ResourceState>
    {edit && (!visible || editing) &&
      <AssetEditor key={edit.id} api={api} selected={edit} enabled={Boolean(editing)} revision={currentRevision}
      close={() => setEdit(undefined)} changed={() => {
        setEdit(undefined); setRefresh((value) => value + 1);
      }} />}
    {history !== undefined && <AssetHistory key={history} api={api} id={history} enabled={visible !== undefined}
      asset={visible?.find((row) => row.id === history)} revision={currentRevision}
      close={() => change({ history: undefined })} />}
    {detail !== undefined && <ExplorationAssetDetail key={detail} api={api} id={detail}
      enabled={visible !== undefined} revision={currentRevision} close={() => onDetail(undefined)} />}
    {observe !== undefined && <Observations key={observe} api={api} asset={observed} revision={currentRevision}
      close={() => setObserve(undefined)} />}
  </Panel>;
}

function ExplorationAssetDetail({ api, id, enabled, revision, close }: {
  api: Api; id: number; enabled: boolean; revision: number; close: () => void;
}) {
  const [refresh, setRefresh] = useState(0);
  const record = useResource<Asset>(api, enabled ? `${assetsPath}/${id}` : null, revision + refresh);

  if (record.value && historicalMonitor(record.value)) return null;
  return <WorkbenchDrawer title="查证资产详情" onDismiss={close}>
    <Button onClick={() => setRefresh((value) => value + 1)}>刷新详情</Button>
    <ResourceState state={record}>{(row) => <>
      <h3>{row.title}</h3>
      <p>{statusNames[row.status] ?? row.status}</p>
      {row.status === 'deferred' && <p>{deferredNotice}</p>}
    </>}</ResourceState>
  </WorkbenchDrawer>;
}

function Pager({ offset, total, change, showTotal = false }: {
  offset: number; total: number; change: (offset: number) => void; showTotal?: boolean;
}) {
  return total > pageSize || offset > 0 ? <div className="knowledge-actions" aria-label="分页">
    <Button disabled={offset === 0} onClick={() => change(Math.max(0, offset - pageSize))}>上一页</Button>
    <span>共 {total} 条</span>
    <Button disabled={offset + pageSize >= total} onClick={() => change(offset + pageSize)}>下一页</Button>
  </div> : showTotal ? <p>共 {total} 条</p> : null;
}

function AssetEditor({ api, selected, enabled, revision, close, changed }: {
  api: Api; selected: Asset; enabled: boolean; revision: number; close: () => void; changed: () => void;
}) {
  const record = useResource<Asset>(api, enabled ? `${assetsPath}/${selected.id}` : null, revision);
  if (record.error) return <Feedback error={record.error} />;
  if (record.value && (record.value.kind !== 'monitor' || historicalMonitor(record.value))) return null;
  const row = record.value ?? selected;
  return <AssetForm key={row.version} api={api} row={row} ready={enabled && record.value !== undefined}
    close={close} changed={changed} />;
}

function AssetForm({ api, row, ready, close, changed }: {
  api: Api; row: Asset; ready: boolean; close: () => void; changed: () => void;
}) {
  const [title, setTitle] = useState(row.title);
  const [active, setActive] = useState(row.status === 'active');
  const [reauthorize, setReauthorize] = useState(false);
  const [daily, setDaily] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const dirty = title !== row.title || active !== (row.status === 'active') || reauthorize;
  const controller = useRef<AbortController>(null);
  useLayoutEffect(() => () => controller.current?.abort(), []);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || !dirty || !title.trim() || pending) return;
    const request = new AbortController();
    controller.current = request;
    setPending(true);
    setError('');
    void api<Asset>(`${assetsPath}/${row.id}`, {
      method: 'PUT', signal: request.signal,
      body: { version: row.version, title, status: active ? 'active' : 'disabled', reauthorize,
        ...(active && reauthorize && daily ? { daily } : {}) },
    }).then(() => { if (!request.signal.aborted) changed(); }).catch((cause: unknown) => {
      if (!request.signal.aborted) setError(errorMessage(cause));
    }).finally(() => { if (!request.signal.aborted) setPending(false); });
  }

  return ready && <FormDrawer title="编辑监控卡片" dirty={dirty} onDismiss={pending ? undefined : close}>
    <form className="form-stack" onSubmit={submit}>
      <Field label="名称"><input required maxLength={120} value={title}
        onChange={(event) => setTitle(event.target.value)} /></Field>
      <label><input type="checkbox" checked={active} onChange={(event) => setActive(event.target.checked)} /> 启用</label>
      <label><input type="checkbox" checked={reauthorize}
        onChange={(event) => setReauthorize(event.target.checked)} /> 用当前会话重新授权</label>
      {active && reauthorize && <label><input type="checkbox" checked={daily}
        onChange={(event) => setDaily(event.target.checked)} /> 委托每日查证，停用卡片或退出本次登录可撤销</label>}
      {error && <Feedback error={error} />}
      <Button variant="primary" type="submit" disabled={!dirty || !title.trim() || pending}>保存</Button>
    </form>
  </FormDrawer>;
}

function Observations({ api, asset, revision, close }: {
  api: Api; asset?: Asset; revision: number; close: () => void;
}) {
  const [offset, setOffset] = useState(0);
  const records = useResource<ObservationPage>(api, asset ? observationsPath(asset.id, pageSize, offset) : null, revision);

  if (!asset) return null;
  const historyOnly = historicalMonitor(asset);
  const state = historyOnly && records.error ? { error: '当前无法查看运行历史。' } : records;
  return <WorkbenchDrawer title={historyOnly ? '运行历史' : '监控运行结果'} onDismiss={close}>
    {historyOnly && <p>{deferredNotice}</p>}
    <ResourceState state={state}>{(data) => historyOnly
      && (data.authorization || !Number.isSafeInteger(data.total) || data.total < 0)
      ? <Feedback error="当前无法查看运行历史。" /> : <>
      {!historyOnly && data.authorization === 'reauthorize' && <p>请编辑卡片并用当前会话重新授权。</p>}
      {data.items.length ? <ul>{data.items.map((entry, index) => {
        const observation = !historyOnly && hasObservationDetails(entry) ? entry : undefined;
        const time = new Date(entry.at);
        return <li key={observation?.id ?? offset + index}>
          {Number.isFinite(time.getTime())
            ? <time dateTime={time.toISOString()}>{time.toLocaleString('zh-CN')}</time>
            : <span>时间不可用</span>}
          {' · '}<span>{observationStatus(entry.status, !observation)}</span>
          {observation && observation.metrics.length > 0 && <dl className="exploration-metrics">
            {observation.metrics.map((metric) => <div key={metric.code}>
              <dt>{metric.label}</dt><dd>{metric.value === null ? '待核' : `${metric.value} ${metric.unit}`}</dd>
            </div>)}
          </dl>}
        </li>;
      })}</ul> : (historyOnly || !data.authorization) && <p>尚未产生监控结果。</p>}
      <Pager offset={offset} total={data.total} change={setOffset} showTotal={historyOnly} />
    </>}</ResourceState>
  </WorkbenchDrawer>;
}

function AssetHistory({ api, id, asset, enabled, revision, close }: {
  api: Api; id: number; asset?: Asset; enabled: boolean; revision: number; close: () => void;
}) {
  const [offset, setOffset] = useState(0);
  const [status, setStatus] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [entry, setEntry] = useState<number>();
  const url = `${assetsPath}/${id}/history`;
  const filters = new URLSearchParams({ limit: String(pageSize), offset: String(offset) });
  if (status) filters.set('status', status);
  const start = calendarEdge(from), end = calendarEdge(to, true);
  if (start) filters.set('from', start);
  if (end) filters.set('to', end);
  const scope = useResource<Asset>(api, enabled && !asset ? `${assetsPath}/${id}` : null, revision);
  const current = enabled && !scope.error ? asset ?? scope.value : undefined;
  const records = useResource<Page<Entry>>(api, current ? `${url}?${filters}` : null, revision);
  const selected = records.error ? undefined : records.value?.items.find((row) => row.id === entry);
  const historyOnly = current !== undefined && historicalMonitor(current);
  const detail = useResource<EntryDetail>(api, selected && !historyOnly ? `${url}/${selected.id}` : null, revision);
  return <WorkbenchDrawer title="查证资产历史" onDismiss={close}>
    <Field label="状态"><select value={status} onChange={(event) => {
      setStatus(event.target.value); setOffset(0); setEntry(undefined);
    }}>
      <option value="">全部</option>
      {Object.entries(statusNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
    </select></Field>
    <Field label="开始时间"><input type="date" value={from} max={to || undefined}
      onChange={(event) => { setFrom(event.target.value); setOffset(0); setEntry(undefined); }} /></Field>
    <Field label="结束时间"><input type="date" value={to} min={from || undefined}
      onChange={(event) => { setTo(event.target.value); setOffset(0); setEntry(undefined); }} /></Field>
    <ResourceState state={scope.error ? { error: scope.error } : records}>{(data) => <>
      {data.items.length ? <ul>{data.items.map((row) => {
        const time = new Date(row.at);
        const name = Object.hasOwn(statusNames, row.status) ? statusNames[row.status] : '状态未知';
        const summary = <>
          {Number.isFinite(time.getTime())
            ? <time dateTime={time.toISOString()}>{time.toLocaleString('zh-CN')}</time>
            : <span>时间不可用</span>}
          {' · '}{name}
          {Number.isSafeInteger(row.version) && ` · 版本 ${row.version}`}
        </>;
        return <li key={row.id}>
          {historyOnly ? <span>{summary}</span>
            : <Button onClick={() => setEntry(row.id)} aria-pressed={row.id === entry}>{summary}</Button>}
        </li>;
      })}</ul> : <p>没有符合条件的历史记录。</p>}
      <Pager offset={offset} total={data.total} change={(value) => { setOffset(value); setEntry(undefined); }} />
    </>}</ResourceState>
    {selected && !historyOnly && <ResourceState state={detail}>{(row) =>
      (row.before || row.after) && <dl className="exploration-metrics">
        {row.before && <div><dt>变更前</dt><dd>{row.before.title} · {statusNames[row.before.status]}</dd></div>}
        {row.after && <div><dt>变更后</dt><dd>{row.after.title} · {statusNames[row.after.status]}</dd></div>}
      </dl>}</ResourceState>}
  </WorkbenchDrawer>;
}
