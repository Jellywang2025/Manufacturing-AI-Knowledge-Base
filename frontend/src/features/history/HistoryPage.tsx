import type { ProColumns } from '@ant-design/pro-components';
import { Alert, Button, Dropdown, Select, Space, Spin, Tag, Typography, type TableProps as AntTableProps } from 'antd';
import { lazy, Suspense, useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { PageResult } from '../../components/PageResult';
import { errorMessage } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { usePagedResource, useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import {
  auditPath, detailPath, downloadAudit, historyFilter, historyFilterFields, historyNumber, historyPaging, historyQuery, historyTargetDenied,
  historyWorkspaceAddress, kindCategory, readHistoryFilters, readHistoryRestore, readHistorySort, readSelection, setSelection,
  type AuditCategory, type AuditRow, type HistoryPageData, type HistoryRow, type HistorySort,
} from './api';
import {
  availableHistory, categories, categoryOrder, historyDate, historyStatuses, kinds, sources, statusLabel,
  type Category, type Kind,
} from './catalog';
import { HistoryDetails, MappingComparison } from './HistoryDetails';
import { HistoryFilters } from './HistoryFilters';
import { useHistoryRecheck } from './use-history-recheck';
import './history.css';

const QualityTrend = lazy(async () => ({ default: (await import('./QualityTrend')).QualityTrend }));
const field = historyQuery;
const comparisonParameters = ['before', 'after', 'compare'] as const;
const ledgerParameters = ['category', 'kind', 'page', 'size', 'sort', 'record', 'id', 'parent', 'before', 'after', 'compare',
  ...historyFilterFields];

export function HistoryPage({ context }: { context: PageContext }) {
  return <div className="page-stack history-page">
    <div className="page-heading"><h1>变更与追溯总览</h1></div>
    <HistoryArea context={context} />
  </div>;
}

export function HistoryArea({ context, pool, auditCategory }: {
  context: PageContext; pool?: Kind[]; auditCategory?: AuditCategory;
}) {
  const [search, , write] = useOptionalSearch();
  const [revision, setRevision] = useState(0);
  const [listInvalidations, setListInvalidations] = useState(0);
  const refresh = useCallback(() => setRevision((prior) => prior + 1), []);
  const refreshListAfterDenial = useCallback(() => setListInvalidations((prior) => prior + 1), []);
  const listRevision = revision + listInvalidations;
  const available = availableHistory(context.profile, pool);
  const permitted = categoryOrder.filter((category) => available.some((kind) => kindCategory(kind) === category));
  const categoryValues = search.getAll(field('category'));
  const kindValues = search.getAll(field('kind'));
  const recordValues = search.getAll(field('record'));
  const requestedCategory = categoryOrder.find((category) => category === categoryValues[0]);
  const requestedKind = kinds.find((kind) => kind === kindValues[0]);
  const requestedRecord = kinds.find((kind) => kind === recordValues[0]);
  const deniedTarget = historyTargetDenied(search, available);
  const workspace = context.workspace;
  const scope = historyWorkspaceAddress(search, context);
  useHistoryRecheck(Boolean(workspace && !scope.denied && !scope.invalid && !deniedTarget && available.length), refresh);
  if (scope.denied) return <Alert type="warning" showIcon message="403 · 无法访问链接指定的企业工作空间" />;
  if (!workspace) return <Alert type="warning" showIcon message="请选择企业工作空间查看历史" />;
  if (deniedTarget) return <PageResult status={403} home="/" description="当前账号无权访问指定历史台账或记录" />;
  if (!available.length) return <Alert type="warning" showIcon message="403 · 当前账号没有历史查看权限" />;

  const targetKind = requestedKind ?? requestedRecord;
  const category = requestedCategory ?? (targetKind ? kindCategory(targetKind) : permitted[0]);
  const candidates = available.filter((kind) => kindCategory(kind) === category);
  const requested = candidates.find((kind) => kind === requestedKind);
  const kind = requested ?? (pool || candidates.length === 1 ? candidates[0] : undefined);
  const selection = readSelection(search, kind ? [kind] : candidates);
  const { page, limit, offset, invalid: invalidPaging } = historyPaging(search);
  const { sort, invalid: invalidSort } = readHistorySort(search);

  const hasDetailTarget = recordValues.length > 0 || search.has(field('id')) || search.has(field('parent'));
  const invalidDetail = hasDetailTarget && (!selection || !detailPath(workspace.id, selection, auditCategory)
    || (search.has(field('parent')) && selection.parent === undefined));
  const repeated = ledgerParameters.some((name) => search.getAll(field(name)).length > 1);
  const invalidCategory = categoryValues.length > 0 && !requestedCategory;
  const invalidKind = kindValues.length > 0 && !requested;
  const mapping = candidates.includes('mapping_version') && (!kind || kind === 'mapping_version');
  const beforeValue = search.get(field('before'));
  const afterValue = search.get(field('after'));
  const compareValue = search.get(field('compare'));
  const before = historyNumber(beforeValue);
  const after = historyNumber(afterValue);
  const invalidComparison = (beforeValue !== null || afterValue !== null || compareValue !== null) && (
    !mapping || (beforeValue !== null && before === undefined) || (afterValue !== null && after === undefined)
    || (before !== undefined && before === after)
    || (compareValue !== null && (compareValue !== '1' || before === undefined || after === undefined || hasDetailTarget))
  );
  const panelValues = search.getAll(field('panel'));
  const invalidPanel = panelValues.length > 1 || (panelValues.length === 1 && panelValues[0] !== '1');
  const restore = readHistoryRestore(search);
  const invalidRestore = restore.requested && (!pool?.includes('mapping_version') || restore.invalid);
  const addressError = [
    scope.invalid && '工作空间参数无效',
    repeated && '链接含有重复的历史参数',
    invalidCategory && '历史类别无效',
    invalidKind && '记录类型与当前历史类别不匹配',
    invalidPaging && '历史分页参数无效',
    invalidSort && '历史排序参数无效',
    invalidDetail && '历史记录参数无效',
    invalidComparison && '映射对比参数无效',
    invalidPanel && '历史页签参数无效',
    invalidRestore && '此历史地址的恢复参数无效',
  ].filter(Boolean).join('。') || undefined;

  function change(values: Record<string, string | undefined>, clear?: 'all' | 'record') {
    const next = new URLSearchParams(search);
    if (!pool && context.profile.is_fde_admin && workspace) next.set('workspace', String(workspace.id));
    if (clear === 'all') {
      for (const name of ['page', 'size', 'sort', ...historyFilterFields, ...comparisonParameters]) next.delete(field(name));
      if (scope.invalid && !context.profile.is_fde_admin) next.delete('workspace');
      if (invalidPanel) next.delete(field('panel'));
      if (invalidRestore) {
        next.delete(field('restore'));
        next.delete(field('restorePeer'));
      }
    }
    if (clear) {
      setSelection(next);
      next.delete(field('compare'));
    }
    for (const [name, value] of Object.entries(values)) {
      if (value) next.set(field(name), value);
      else next.delete(field(name));
    }
    write(next);
  }

  function open(row: HistoryRow) {
    const next = new URLSearchParams(search);
    if (!pool && context.profile.is_fde_admin && workspace) next.set('workspace', String(workspace.id));
    setSelection(next, row);
    next.delete(field('compare'));
    write(next);
  }

  const audit = category === 'audit';
  const comparing = mapping && before !== undefined && after !== undefined && before !== after && compareValue === '1';
  const statuses = historyStatuses(kind ? [kind] : candidates);
  const filters = readHistoryFilters(search, audit, statuses);
  const validFilters = !addressError && Object.keys(filters.errors).length === 0;
  const filter = historyFilter(filters.values, audit, auditCategory);
  const list = new URLSearchParams(filter);
  list.set('limit', String(limit));
  list.set('offset', String(offset));
  if (sort) list.set('sort', sort);
  if (!audit) {
    list.set('category', category);
    if (kind) list.set('kind', kind);
  }
  const actor = kind ? sources[kind].actor : '各记录所示操作人';

  const remote = {
    sort, onSort: (value: HistorySort | undefined) => change({ sort: value, page: undefined }, 'record'),
    page, size: limit, onPage: (next: number, size: number) =>
      change({ page: next === 1 ? undefined : String(next), size: size === 20 ? undefined : String(size) }, 'record'),
  };
  const auditFilter = filter.toString();
  const filterVersion = JSON.stringify([workspace.id, category, kind, auditCategory,
    (addressError ? search.toString() : historyFilterFields.map((name) => search.getAll(field(name))))]);

  function resetFilters() {
    if (addressError) {
      change({ category: invalidCategory || categoryValues.length > 1 ? undefined : requestedCategory,
        kind: invalidKind || kindValues.length > 1 ? undefined : requestedKind }, 'all');
      return;
    }
    change({ ...Object.fromEntries(historyFilterFields.map((name) => [name, undefined])), page: undefined }, 'record');
  }

  return <section className="history-area" aria-label="历史台账">
    {permitted.length > 1 && <div className="history-categories" role="group" aria-label="历史类别">
      {permitted.map((item) => <Button key={item} type={item === category ? 'primary' : 'default'}
        aria-pressed={item === category} onClick={() => {
          if (item !== category) change({ category: item, kind: undefined }, 'all');
        }}>{categories[item]}</Button>)}
    </div>}
    {candidates.length > 1 && <div>
      <Select aria-label="记录类型" value={kind ?? 'all'} style={{ minWidth: 172 }}
        options={[
          ...(!pool ? [{ value: 'all', label: '全部记录类型' }] : []),
          ...candidates.map((source) => ({ value: source, label: sources[source].label })),
        ]}
        onChange={(value) => change({ kind: value === 'all' ? undefined : value }, 'all')} />
    </div>}
    <HistoryFilters key={filterVersion} search={search} filters={filters} audit={audit} actor={actor}
      statuses={statuses} addressError={addressError} reset={resetFilters}
      apply={(values) => change({ ...values, page: undefined }, 'record')} />
    {validFilters && <>
      {category === 'quality' && <Suspense fallback={<Spin aria-label="正在加载体检趋势" />}>
        <QualityTrend api={context.api} revision={revision} />
      </Suspense>}
      {audit ? <AuditTable key={workspace.id} context={context} url={auditPath + '?' + list}
        revision={listRevision} refresh={refresh} open={(auditRow) => open({
          category: 'audit', kind: 'audit', id: auditRow.id, title: auditRow.action_label, status: auditRow.action,
          created_at: auditRow.created_at, actor_id: auditRow.user_id, parent_id: null,
        })}
        toolbar={[<AuditExport key={auditFilter} context={context} filter={auditFilter} />]} remote={remote} />
        : <RecordsTable context={context} category={category}
          url={'/workspaces/' + workspace.id + '/history?' + list} revision={listRevision}
          refresh={refresh} open={open} remote={remote}
          choose={mapping ? (slot, id) => change({ [slot]: String(id), compare: undefined }, 'record') : undefined}
          before={before} after={after} compare={() => change({ compare: '1' })} />}
      {comparing && <MappingComparison key={JSON.stringify([workspace.id, before, after])} context={context} before={before} after={after}
        revision={revision} onAccessLost={refreshListAfterDenial} close={() => change({ compare: undefined })} />}
      {selection && !comparing && <HistoryDetails key={JSON.stringify([workspace.id, selection.kind, selection.id, selection.parent])}
        context={context} selection={selection} auditCategory={auditCategory}
        revision={revision} onAccessLost={refreshListAfterDenial} close={() => change({}, 'record')} />}
    </>}
  </section>;
}

type PageControls = {
  page: number; size: number; onPage: (page: number, size: number) => void;
  sort?: HistorySort; onSort: (sort: HistorySort | undefined) => void;
};
type TableProps = {
  context: PageContext; url: string; revision: number; refresh: () => void; remote: PageControls;
};

function timeColumn<Row extends { created_at: string }>(sort?: HistorySort): ProColumns<Row> {
  return {
    title: '时间', dataIndex: 'created_at', width: 166, sorter: true,
    sortOrder: sort === 'created_at:asc' ? 'ascend' : sort === 'created_at:desc' ? 'descend' : null,
    render: (_, row) => historyDate(row.created_at),
  };
}

function timeSortChange<Row extends object>(onSort: PageControls['onSort']): AntTableProps<Row>['onChange'] {
  return (_, __, sorter, { action }) => {
    if (action !== 'sort' || Array.isArray(sorter)) return;
    const order = sorter.order;
    onSort(order === 'ascend' ? 'created_at:asc' : order === 'descend' ? 'created_at:desc' : undefined);
  };
}

function RecordsTable({ context, category, url, revision, refresh, remote, open, choose, before, after, compare }: TableProps & {
  category: Category; open: (row: HistoryRow) => void; choose?: (slot: 'before' | 'after', id: string | number) => void;
  before?: number; after?: number; compare: () => void;
}) {
  const query = useResource<HistoryPageData>(context.api, url, revision);
  const records = !query.error ? query.value : undefined;
  const columns: ProColumns<HistoryRow>[] = [
    { title: '记录', dataIndex: 'title', width: 205, ellipsis: true,
      render: (_, row) => {
        const label = recordName(row);
        return <Typography.Text ellipsis={{ tooltip: label }} copyable={row.kind === 'contract' ? { text: row.title } : undefined}>
          {label}
        </Typography.Text>;
      } },
    { title: '状态 / 类型', dataIndex: 'status', width: 135,
      render: (_, row) => <Space size={4} wrap><Tag bordered={false}>{statusLabel(row.status)}</Tag>
        <span>{sources[row.kind].label}</span></Space> },
    timeColumn<HistoryRow>(remote.sort),
    { title: '操作人', dataIndex: 'actor_id', width: 160, render: (_, row) => (
      <span>{sources[row.kind].actor} {row.actor_id ?? (row.kind === 'governance_draft' && row.status === 'PENDING' ? '待审批' : '未知')}</span>
    ) },
    { title: '操作', key: 'actions', fixed: 'right', width: choose ? 156 : 84, render: (_, record) => <Space size={2}>
      <Button type="link" aria-label={'查看 ' + recordName(record)} onClick={() => open(record)}>查看</Button>
      {choose && record.kind === 'mapping_version' && <Dropdown trigger={['click']} menu={{
        items: [
          { key: 'before', label: '设为基准版本', disabled: String(after) === String(record.id) },
          { key: 'after', label: '设为对比版本', disabled: String(before) === String(record.id) },
        ],
        onClick: ({ key }) => choose(key === 'before' ? 'before' : 'after', record.id),
      }}><Button aria-label={'选择版本 ' + record.id}>选版本</Button></Dropdown>}
    </Space> },
  ];
  return <div className="history-results" aria-busy={query.pending} data-history-results={category} data-total={records?.total}>
    {query.error && <Alert type="error" showIcon message={query.error} />}
    <BusinessTable id={'history-' + category} rows={records?.items ?? []} columns={columns}
      rowKey={(row) => row.kind + ':' + row.id} remote={{ ...remote, total: records?.total ?? 0 }}
      loading={query.pending} onRefresh={refresh} onChange={timeSortChange<HistoryRow>(remote.onSort)}
      empty="没有符合条件的历史记录"
      toolbar={choose ? [
        before !== undefined && <Tag key="before">基准版本 {before}</Tag>,
        after !== undefined && <Tag key="after">对比版本 {after}</Tag>,
        <Button key="diff" onClick={compare} disabled={!before || !after || before === after}>对比版本</Button>,
      ] : undefined} />
  </div>;
}

function recordName(row: HistoryRow) {
  if (row.kind === 'governance_draft') return proposalName(row.title);
  if (row.kind === 'quality_check' || row.kind === 'mapping_version') return row.title + ' #' + row.id;
  return row.title;
}

function proposalName(value: string) {
  const names: Record<string, string> = { publication: '调整企业 MCP 发布状态', mapping: '生效对象与表映射',
    ruling: '创建指标口径裁决卡', settlement: '补录结算依据',
    acl: '变更文档阅读范围', transfer: '转存过程附件到企业空间' };
  return names[value] ?? value;
}

function AuditTable({ context, url, revision, refresh, remote, open, toolbar }: TableProps & {
  open: (row: AuditRow) => void; toolbar: ReactNode[];
}) {
  const query = usePagedResource<AuditRow>(context.api, url, revision);
  const records = !query.error ? query.value : undefined;
  return <div className="history-results" aria-busy={query.pending} data-history-results="audit" data-total={records?.total}>
    {query.error && <Alert type="error" showIcon message={query.error} />}
    <BusinessTable id="history-audit" rows={records?.items ?? []} rowKey="id" remote={{ ...remote, total: records?.total ?? 0 }}
      loading={query.pending} onRefresh={refresh} onChange={timeSortChange<AuditRow>(remote.onSort)}
      toolbar={toolbar} empty="没有符合条件的审计记录" columns={[
        { title: '操作动作', dataIndex: 'action_label', width: 195, ellipsis: true },
        { title: '操作人', dataIndex: 'actor_name', width: 132, ellipsis: true },
        { title: '来源 IP', dataIndex: 'ip', width: 128, ellipsis: true },
        timeColumn<AuditRow>(remote.sort),
        { title: '操作', width: 90, key: 'detail', fixed: 'right', render: (_, row) =>
          <Button type="link" aria-label={'查看审计 ' + row.id} onClick={() => open(row)}>查看</Button> },
      ]} />
  </div>;
}

function AuditExport({ context, filter }: { context: PageContext; filter: string }) {
  const active = useRef<AbortController>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  useEffect(() => () => active.current?.abort(), []);
  async function request() {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setPending(true);
    setError(undefined);
    try {
      await downloadAudit(context, new URLSearchParams(filter), controller.signal);
    } catch (cause) {
      if (!controller.signal.aborted && !context.signal.aborted) setError(errorMessage(cause));
    } finally {
      if (active.current === controller) active.current = null;
      if (!controller.signal.aborted && !context.signal.aborted) setPending(false);
    }
  }
  return <Space wrap>
    <Button onClick={() => { void request(); }} loading={pending}>导出 CSV</Button>
    {error && <Alert type="error" showIcon message={error} />}
  </Space>;
}
