import type { ColumnsState } from '@ant-design/pro-components';
import { useQueryClient } from '@tanstack/react-query';
import { App, Button as AntButton, Select, Typography } from 'antd';
import { BusinessTable } from '../../../components/BusinessTable';
import { ArrowDown, ArrowDownUp, ArrowUp, RefreshCw } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent, type Key, type ThHTMLAttributes } from 'react';
import { ConfirmDialog, FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { refreshNotifications, useMutation, usePagedResource, useResource } from '../../../lib/use-resource';
import { dbNames, formText, ingestionPath, landedMessage, type Batch, type DbType, type Source } from './api';
import { TargetFields } from './Upload';

const dateTime = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
const examples: Record<DbType, string> = {
  postgresql: 'postgresql://reader@db:5432/erp', sqlite: 'sqlite:////data/sources/1/source.sqlite3',
  mssql: 'mssql://reader@db:1433/erp', mysql: 'mysql://reader@db:3306/erp', oracle: 'oracle://reader@db:1521/erp',
  feishu_bitable: 'feishu://应用ID/多维表格标识/数据表ID',
};

function ConfigureSource({ api, source, onSaved, close }: { api: Api; source?: Source; onSaved: () => void; close: () => void }) {
  const save = useMutation();
  const probe = useMutation();
  const [kind, setKind] = useState<DbType>(source?.db_type ?? 'postgresql');
  const [addresses, setAddresses] = useState<Partial<Record<DbType, string>>>({});
  const [showProbe, setShowProbe] = useState(false);
  const [validation, setValidation] = useState<string>();
  const feishu = kind === 'feishu_bitable';
  const config = source?.connector_config;
  const pending = save.pending || probe.pending;
  const needsReplacementPassword = Boolean(source && source.db_type !== 'sqlite' && source.password_masked !== '');
  const blocksCredentialRemoval = kind === 'sqlite' && needsReplacementPassword;
  const canConfirmEmptyPassword = source?.password_masked === undefined && source?.db_type === kind && kind !== 'sqlite' && !feishu;
  const requiresPassword = feishu || (kind !== 'sqlite' && needsReplacementPassword && !canConfirmEmptyPassword);
  const [emptyPasswordConfirmation, setEmptyPasswordConfirmation] = useState<ReturnType<typeof payload>>();

  function payload(form: HTMLFormElement) {
    const values = new FormData(form);
    return {
      name: formText(values, 'name'), source_system: formText(values, 'source_system'), db_type: kind,
      connection_uri: formText(values, 'connection_uri'), password: String(values.get('password') ?? ''),
      ...(feishu ? { connector_config: {
        modified_field: formText(values, 'modified_field'), fingerprint_field: formText(values, 'fingerprint_field'),
        source_fingerprint: formText(values, 'source_fingerprint'),
      } } : {}),
    };
  }

  function saveSource(body: ReturnType<typeof payload>, form?: HTMLFormElement) {
    void save.run(async () => {
      await api(`${ingestionPath}/datasources${source ? `/${source.datasource_id}` : ''}`, { method: source ? 'PUT' : 'POST', body });
      form?.reset();
      onSaved();
    }, '');
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const body = payload(form);
    if (blocksCredentialRemoval || (requiresPassword && !body.password)) {
      setValidation(blocksCredentialRemoval ? '原连接可能使用密码，请新建 SQLite 数据源。' : '请填写当前连接的完整凭据。');
      return;
    }
    if (canConfirmEmptyPassword && !body.password) {
      setEmptyPasswordConfirmation(body);
      return;
    }
    saveSource(body, form);
  }

  return <FormDrawer title={source ? '编辑只读数据源' : '配置只读数据源'} onDismiss={pending ? undefined : close}>
    <form className="form-stack" onSubmit={submit} onChange={() => {
      setShowProbe(false);
      setValidation(undefined);
      setEmptyPasswordConfirmation(undefined);
    }}>
      <Field label="数据源名称"><input name="name" required maxLength={120} defaultValue={source?.name} disabled={pending} /></Field>
      <Field label="来源系统"><input name="source_system" placeholder="例如 ERP" required maxLength={120}
        defaultValue={source?.source_system} disabled={pending} /></Field>
      <Field label="数据库类型"><select value={kind} disabled={pending} onChange={(event) => setKind(event.target.value as DbType)}>
        {Object.entries(dbNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
      </select></Field>
      <Field label="连接地址" hint={source ? '保存会替换原连接配置。请重新填写完整连接地址及适用凭据。' : kind === 'sqlite' ? '请使用工作空间源库目录中的绝对路径。'
        : feishu ? '填写应用 ID、多维表格标识和数据表 ID。' : '使用源库只读账号，密码单独填写。'}>
        <input name="connection_uri" value={addresses[kind] ?? ''} onChange={(event) => {
          const address = event.target.value;
          setAddresses((current) => ({ ...current, [kind]: address }));
        }} required maxLength={2048} autoComplete="off" spellCheck={false} disabled={pending} placeholder={examples[kind]} />
      </Field>
      {kind !== 'sqlite' && <Field label={feishu ? '应用密钥' : '只读密码'}>
        <input key={kind} name="password" type="password" autoComplete="new-password" maxLength={256}
          required={requiresPassword} disabled={pending} />
      </Field>}
      {feishu && <>
        <Field label="修改时间列"><input name="modified_field" required maxLength={128} defaultValue={config?.modified_field} disabled={pending} /></Field>
        <Field label="来源指纹列"><input name="fingerprint_field" required maxLength={128} defaultValue={config?.fingerprint_field} disabled={pending} /></Field>
        <Field label="本系统来源指纹" hint="同步时跳过带此指纹的记录。"><input name="source_fingerprint" required maxLength={128}
          defaultValue={config?.source_fingerprint} disabled={pending} /></Field>
      </>}
      {blocksCredentialRemoval && <p className="muted">原连接可能使用密码，请新建 SQLite 数据源。</p>}
      <Feedback error={validation} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending}>取消</Button>
        <Button disabled={pending} onClick={(event) => {
          const form = event.currentTarget.form;
          if (blocksCredentialRemoval || !form?.reportValidity()) return;
          const body = payload(form);
          if (canConfirmEmptyPassword && !body.password) {
            setValidation('测试连通前请填写当前连接的完整凭据。');
            return;
          }
          setShowProbe(true);
          void probe.run(async () => {
            const { reachable } = await api<{ reachable: boolean }>(`${ingestionPath}/datasources/test`, { method: 'POST', body });
            if (!reachable) throw new ApiError(422, '无法连接数据源，请核对配置');
          }, '只读连接测试通过');
        }}>{probe.pending ? '正在测试…' : '测试连通'}</Button>
        <Button variant="primary" type="submit" disabled={pending || blocksCredentialRemoval}>{save.pending ? '正在保存…' : '保存数据源'}</Button>
      </div>
    </form>
    {showProbe && <Feedback {...probe.result} />}
    <Feedback error={save.result.error} />
    {emptyPasswordConfirmation && <ConfirmDialog title="确认无密码保存" onDismiss={() => setEmptyPasswordConfirmation(undefined)}>
      <p role="alert">无法确定原连接是否使用密码。无密码保存会清空或覆盖原有密码，请确认当前连接无需密码。</p>
      <div className="form-actions">
        <Button onClick={() => setEmptyPasswordConfirmation(undefined)}>取消</Button>
        <Button variant="danger" onClick={() => {
          setEmptyPasswordConfirmation(undefined);
          saveSource(emptyPasswordConfirmation);
        }}>确认保存</Button>
      </div>
    </ConfirmDialog>}
  </FormDrawer>;
}

function SyncSource({ api, sources, refreshBatches }: { api: Api; sources: Source[]; refreshBatches: () => void }) {
  const queries = useQueryClient();
  const sync = useMutation();
  const [result, setResult] = useState<Batch>();
  const [showFeedback, setShowFeedback] = useState(false);
  const [selected, setSelected] = useState('');
  const feishu = sources.some((source) => String(source.datasource_id) === selected && source.db_type === 'feishu_bitable');

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const docNo = formText(form, 'doc_no_column');
    setResult(undefined);
    setShowFeedback(true);
    void sync.run(async () => {
      try {
        const batch = await api<Batch>(`${ingestionPath}/datasources/${formText(form, 'source_id')}/sync`, {
          method: 'POST', body: { ...(!feishu ? { query: formText(form, 'query') } : {}), target_table: formText(form, 'target_table'),
            ...(docNo ? { doc_no_column: docNo } : {}) },
        });
        setResult(batch);
      } catch (error) {
        // 503 返回前可能已登记失败批次，通知仅以当前权限下重新读取的结果为准。
        if (error instanceof ApiError && error.status === 503) void refreshNotifications(queries, 'sync');
        throw error;
      } finally {
        refreshBatches();
      }
    }, '');
  }

  return <>
    <form className="form-stack" onSubmit={submit}>
      <Field label="只读数据源"><select name="source_id" value={selected} required disabled={sync.pending} onChange={(event) => {
        setSelected(event.target.value);
        setShowFeedback(false);
      }}>
        <option value="" disabled>请选择数据源</option>
        {sources.map((source) => <option key={source.datasource_id} value={source.datasource_id}>{source.name}</option>)}
      </select></Field>
      {!feishu && <Field label="只读查询" hint="每次执行一条 SELECT 或 WITH … SELECT。请给计算列设置列名。">
        <textarea name="query" className="code-text" rows={4} required maxLength={24000} spellCheck={false}
          placeholder="SELECT sales_order_no, contract_no FROM sales_orders" />
      </Field>}
      <TargetFields />
      <div className="form-actions"><Button variant="primary" type="submit" disabled={sync.pending}>
        <RefreshCw size={14} aria-hidden="true" />{sync.pending ? '正在同步…' : '同步并落仓'}
      </Button></div>
    </form>
    {showFeedback && <Feedback error={sync.result.error} message={result ? landedMessage(result) : undefined} />}
  </>;
}

function BatchStatus({ status }: { status: string }) {
  const known: Record<string, string> = { completed: '已落仓', processing: '处理中', failed: '落仓失败' };
  return <span className="ingestion-status" data-state={status}><span aria-hidden="true" />{known[status] ?? status}</span>;
}

function BatchDetail({ api, id, onClose }: { api: Api; id: number; onClose: () => void }) {
  const batch = useResource<Batch>(api, `${ingestionPath}/batches/${id}`);
  return <WorkbenchDrawer title={`落仓批次 ${id}`} onDismiss={onClose}>
    <ResourceState state={batch}>{(item) => <dl className="ingestion-facts ingestion-batch-detail">
      <div><dt>状态</dt><dd><BatchStatus status={item.status} /></dd></div>
      <div><dt>来源系统</dt><dd>{item.source_system}</dd></div>
      <div><dt>目标原始表</dt><dd><code>{item.target_table}</code></dd></div>
      <div><dt>落仓行数</dt><dd className="tabular">{item.row_count.toLocaleString('zh-CN')}</dd></div>
      <div><dt>创建时间</dt><dd className="tabular">{dateTime.format(new Date(item.created_at))}</dd></div>
      {item.datasource_id !== null && <div><dt>数据源编号</dt><dd className="tabular">{item.datasource_id}</dd></div>}
      {item.filename && <div><dt>原始文件</dt><dd>{item.filename}</dd></div>}
      {item.sheet_name && <div><dt>工作表</dt><dd>{item.sheet_name}</dd></div>}
      {item.storage_key && <div><dt>归档位置</dt><dd><code>{item.storage_key}</code></dd></div>}
    </dl>}</ResourceState>
    <div className="form-actions"><Button onClick={onClose}>关闭详情</Button></div>
  </WorkbenchDrawer>;
}

function BatchHeaderCell({ children, ...props }: ThHTMLAttributes<HTMLTableCellElement>) {
  const sort = props['aria-sort'];
  const Icon = sort === 'ascending' ? ArrowUp : sort === 'descending' ? ArrowDown : ArrowDownUp;
  return <th {...props}>{sort
    ? <AntButton type="text" size="small" icon={<Icon size={14} aria-hidden="true" />} iconPosition="end">{children}</AntButton>
    : children}</th>;
}

const batchTableComponents = { header: { cell: BatchHeaderCell } };

function BatchLedger({ api, revision, sync }: { api: Api; revision: number; sync: boolean }) {
  const [search, update, setSearch] = useOptionalSearch();
  const { modal } = App.useApp();
  const batchId = Number(search.get('batch'));
  const detail = Number.isSafeInteger(batchId) && batchId > 0 ? batchId : undefined;
  const compact = detail !== undefined;
  const [columns, setColumns] = useState<Record<string, ColumnsState>>({});
  const requestedSize = Number(search.get('batches.size'));
  const size = [20, 50, 100].includes(requestedSize) ? requestedSize : 20;
  const requestedPage = Number(search.get('batches.page'));
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 && (requestedPage - 1) * size <= 2_147_483_647
    ? requestedPage : 1;
  const keyword = search.get('batches.q')?.slice(0, 120) ?? '';
  const requestedStatus = search.get('batches.status');
  const status = requestedStatus === 'completed' || requestedStatus === 'failed' || requestedStatus === 'processing'
    ? requestedStatus : undefined;
  const order = search.get('batches.order');
  const query = new URLSearchParams({ limit: String(size), offset: String((page - 1) * size) });
  if (keyword.trim()) query.set('q', keyword.trim());
  if (status) query.set('status', status);
  if (order === 'asc' || order === 'desc') query.set('row_count_order', order);
  const [refresh, setRefresh] = useState(0);
  const reload = () => setRefresh((value) => value + 1);
  const batches = usePagedResource<Batch>(api, `${ingestionPath}/batches?${query}`, revision + refresh);
  const selected = useRef<Key[]>([]);
  const [selectedKeys, select] = useState<Key[]>([]);
  const [rerunResult, setRerunResult] = useState<string>();
  const rerun = useMutation();
  const authority = useRef<AbortController | null>(null);
  const confirmation = useRef<ReturnType<typeof modal.confirm> | null>(null);
  useEffect(() => {
    if (!sync) return;
    const controller = new AbortController();
    authority.current = controller;
    return () => {
      controller.abort();
      authority.current = null;
      confirmation.current?.destroy();
      confirmation.current = null;
    };
  }, [api, sync]);

  function setSelected(keys: Key[]) {
    selected.current = keys;
    select(keys);
  }

  function changeGrid(values: Record<string, string | number | undefined>, replace = true) {
    const next = new URLSearchParams(search);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(`batches.${key}`, String(value)); else next.delete(`batches.${key}`);
    }
    setSearch(next, { replace });
  }

  function confirmRerun() {
    const ids = selected.current.slice();
    const signal = authority.current?.signal;
    if (!sync || !signal || !ids.length || rerun.pending || confirmation.current) return;
    confirmation.current = modal.confirm({
      title: `重跑所选的 ${ids.length} 个同步批次？`, okText: '重跑', cancelText: '取消',
      afterClose: () => { confirmation.current = null; },
      onOk: () => rerun.run(async () => {
        const failures: string[] = [];
        for (const id of ids) {
          signal.throwIfAborted();
          try {
            const result = await api<Batch>(`${ingestionPath}/batches/${id}/rerun`, { method: 'POST', signal });
            if (result.status !== 'completed') failures.push(`批次 ${id} · 未完成落仓`);
          } catch (error) {
            signal.throwIfAborted();
            failures.push(`批次 ${id} · ${errorMessage(error)}`);
          }
        }
        setRerunResult(`已重跑 ${ids.length - failures.length} 个批次${failures.length ? `，${failures.length} 个失败：${failures.join('；')}` : '。'}`);
        setSelected([]);
        reload();
      }, ''),
    });
  }

  return <Panel title="落仓批次台账">
    <div className="list-actions"><Button onClick={reload}>
      <RefreshCw size={14} aria-hidden="true" />刷新台账
    </Button></div>
    <Feedback error={batches.error ?? (sync ? rerun.result.error : undefined)} message={sync ? rerunResult : undefined} />
    <div className="table-scroll" role="region" tabIndex={0} aria-label="落仓批次记录">
      <BusinessTable id="batches" rows={batches.value?.items ?? []} rowKey="batch_id" onRefresh={reload}
        components={batchTableComponents} compact={compact}
        columnsState={{ value: compact ? { ...columns, batch_id: { ...columns.batch_id, show: true } } : columns,
          onChange: compact ? undefined : setColumns }}
        loading={batches.pending}
        remote={{ total: batches.value?.total ?? 0, page, size, keyword,
          onPage: (nextPage, nextSize) => changeGrid({ page: nextPage === 1 ? undefined : nextPage, size: nextSize === 20 ? undefined : nextSize }),
          onKeyword: (q) => { setSelected([]); changeGrid({ q, page: undefined }); } }}
        toolbar={[<Select key="status" aria-label="批次状态" placeholder="全部状态" virtual={false} allowClear value={status}
          onChange={(value) => { setSelected([]); changeGrid({ status: value, page: undefined }); }}
          options={[{ value: 'completed', label: '已落仓' }, { value: 'processing', label: '处理中' },
            { value: 'failed', label: '落仓失败' }]} />]}
        selection={sync ? { selectedRowKeys: selectedKeys, onChange: setSelected, preserveSelectedRowKeys: true,
          getCheckboxProps: (item) => ({ disabled: rerun.pending || item.datasource_id === null || item.status === 'processing' }) } : undefined}
        actions={sync ? () => <Button onClick={confirmRerun} disabled={rerun.pending}>重跑所选批次</Button> : undefined}
        empty="当前筛选没有落仓批次" columns={[
        { title: '批次', dataIndex: 'batch_id',
          render: (_, item) => <Typography.Text copyable={{ text: String(item.batch_id) }}><Button className="ingestion-detail-button tabular" aria-label={`查看批次 ${item.batch_id}`}
            onClick={() => update('batch', String(item.batch_id))}>{item.batch_id}</Button></Typography.Text> },
        { title: '来源系统', dataIndex: 'source_system', ellipsis: true },
        { title: '目标原始表', dataIndex: 'target_table', hideInTable: compact,
          render: (_, item) => <code>{item.target_table}</code> },
        { title: '行数', dataIndex: 'row_count', align: 'right',
          onHeaderCell: () => ({
            'aria-sort': order === 'asc' ? 'ascending' : order === 'desc' ? 'descending' : 'none',
            onClick: () => changeGrid({ order: order === 'asc' ? 'desc' : order === 'desc' ? undefined : 'asc',
              page: undefined }, false),
          }) },
        { title: '状态', dataIndex: 'status', render: (_, item) => <BatchStatus status={item.status} /> },
        { title: '创建时间', dataIndex: 'created_at', hideInTable: compact,
          render: (_, item) => dateTime.format(new Date(item.created_at)) },
      ]} />
    </div>
    {detail !== undefined && <BatchDetail api={api} id={detail} onClose={() => update('batch')} />}
  </Panel>;
}

export function Sources({ api, read, configure, sync, revision, refreshBatches }: {
  api: Api; read: boolean; configure: boolean; sync: boolean; revision: number; refreshBatches: () => void;
}) {
  const [sourceRevision, setSourceRevision] = useState(0);
  const canListSources = read || sync || configure;
  const sources = useResource<Source[]>(api, canListSources ? `${ingestionPath}/datasources` : null, sourceRevision);
  const [editor, setEditor] = useState<Source | 'new'>();
  const [removing, setRemoving] = useState<Source>();
  const [notice, setNotice] = useState<string>();
  const deletion = useMutation();
  const reload = () => setSourceRevision((current) => current + 1);

  return <>
    <div className="ingestion-source-grid">
      {configure && <div className="list-actions"><Button variant="primary" onClick={() => setEditor('new')}>配置只读数据源</Button></div>}
      <Feedback message={notice} />
      {canListSources && <Panel title={sync ? '执行只读同步' : '已配置的只读数据源'}>
        <ResourceState state={sources}>{(items) => items.length ? <>
          <BusinessTable id="datasources" rows={items} rowKey="datasource_id" onRefresh={reload} columns={[
            { title: '数据源名称', dataIndex: 'name', ellipsis: true },
            { title: '来源系统', dataIndex: 'source_system' },
            { title: '数据源类型', dataIndex: 'db_type', render: (_, item) => dbNames[item.db_type] },
            { title: '凭据', key: 'credentials', render: (_, item) => item.password_masked && <code aria-label="密码掩码">{item.password_masked}</code> },
            { title: '操作', key: 'actions', fixed: 'right', hideInTable: !configure, render: (_, item) => <div className="list-actions">
              <Button aria-label={`编辑${item.name}`} onClick={() => setEditor(item)}>编辑</Button>
              <Button aria-label={`删除${item.name}`} onClick={() => setRemoving(item)}>删除</Button>
            </div> },
          ]} />
          {sync && <SyncSource api={api} sources={items} refreshBatches={refreshBatches} />}
        </> : <p className="muted">当前工作空间还没有配置只读数据源。</p>}</ResourceState>
      </Panel>}
    </div>
    {configure && editor && <ConfigureSource key={editor === 'new' ? 'new' : editor.datasource_id}
      api={api} source={editor === 'new' ? undefined : editor} close={() => setEditor(undefined)} onSaved={() => {
        setEditor(undefined);
        setNotice('已保存只读数据源');
        reload();
      }} />}
    {configure && removing && <ConfirmDialog title="删除数据源" onDismiss={deletion.pending ? undefined : () => setRemoving(undefined)}>
      <p>删除「{removing.name}」后无法再同步，已落仓记录仍可查询。</p>
      <Feedback error={deletion.result.error} />
      <div className="form-actions"><Button disabled={deletion.pending} onClick={() => setRemoving(undefined)}>取消</Button>
        <Button variant="danger" disabled={deletion.pending} onClick={() => void deletion.run(async () => {
          await api(`${ingestionPath}/datasources/${removing.datasource_id}`, { method: 'DELETE' });
          setRemoving(undefined);
          setNotice('数据源已删除');
          reload();
        }, '')}>确认删除</Button></div>
    </ConfirmDialog>}
    {read && <BatchLedger key={String(sync)} api={api} revision={revision} sync={sync} />}
  </>;
}
