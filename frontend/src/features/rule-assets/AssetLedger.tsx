import type { ProColumns } from '@ant-design/pro-components';
import { Alert, Button, Input, Select, Space } from 'antd';
import type { Key, ReactNode } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import type { Api } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useResource } from '../../lib/use-resource';
import { historyFilter, historyPaging, historyQuery, normalizeHistoryFilters } from '../history/api';
import { ledgerField, statusNames, type Page } from './api';

const filterKeys = ['q', 'status', 'actor', 'from', 'to', 'page', 'size', 'risk'];

export function AssetLedger<Row extends { id?: number } | { asset_id: number }>({
  api, path, name, workspaceId, columns, revision, refresh, statuses, toolbar = [], filterActor = false,
  selection, rowKey,
}: {
  api: Api; path: string; name: string; workspaceId: number; columns: ProColumns<Row>[];
  revision: number; refresh: () => void; statuses?: string[]; toolbar?: ReactNode[]; filterActor?: boolean;
  rowKey?: (row: Row) => number;
  selection?: { selectedRowKeys: number[]; preserveSelectedRowKeys: boolean; onChange: (ids: Key[]) => void };
}) {
  const [search, , setSearch] = useOptionalSearch();
  const field = (key: string) => ledgerField(workspaceId, name, key);
  const read = (key: string) => search.get(field(key)) ?? '';
  const relevant = new URLSearchParams();
  for (const key of ['page', 'size']) {
    const value = search.get(field(key));
    if (value !== null) relevant.set(historyQuery(key), value);
  }
  const { page, limit, offset, invalid } = historyPaging(relevant);
  const keyword = read('q');
  const status = read('status');
  const actor = filterActor ? read('actor') : '';
  const from = read('from');
  const to = read('to');
  const filters = normalizeHistoryFilters({
    q: keyword.trim() ? keyword : null, status: status || null, actor: actor || null,
    from: from || null, to: to || null,
  }, false, statuses ?? []);
  const problems = Object.values(filters.errors);
  if (invalid) problems.push('分页参数无效');
  const params = historyFilter(filters.values, false);
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  const resource = useResource<Page<Row>>(api, problems.length ? null : `${path}${path.includes('?') ? '&' : '?'}${params}`,
    revision, false, true);
  const error = resource.error ?? problems.join('。');

  function write(values: Record<string, string | undefined>) {
    const next = new URLSearchParams(search);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(field(key), value);
      else next.delete(field(key));
    }
    setSearch(next);
  }

  return <div className="rule-ledger">
    <Space wrap className="rule-ledger-filters">
      {statuses && <Select allowClear aria-label="筛选状态" placeholder="全部状态" value={status || undefined}
        options={statuses.map((value) => ({ value, label: statusNames[value] ?? value }))}
        onChange={(value) => write({ status: value, page: undefined })} />}
      {filterActor && <Input allowClear inputMode="numeric" maxLength={10}
        aria-label="操作人编号" placeholder="操作人编号" value={actor}
        onChange={(event) => write({ actor: event.target.value, page: undefined })} />}
      <Input type="date" aria-label="开始日期" value={from} max={to || '9999-12-31'}
        onChange={(event) => write({ from: event.target.value, page: undefined })} />
      <Input type="date" aria-label="结束日期" value={to} min={from || undefined} max="9999-12-31"
        onChange={(event) => write({ to: event.target.value, page: undefined })} />
      <Button onClick={() => write(Object.fromEntries(filterKeys.map((key) => [key, undefined])))}>重置筛选</Button>
    </Space>
    {error && <Alert type="error" showIcon message={error} />}
    <BusinessTable<Row> id={name} rowKey={rowKey ?? ((row) => 'id' in row ? row.id ?? 0 : 0)}
      rows={error ? [] : resource.value?.items ?? []} columns={columns} compact
      onRefresh={refresh} loading={!error && resource.pending} toolbar={toolbar} selection={selection}
      remote={{
        total: error ? 0 : resource.value?.total ?? 0, page, size: limit, keyword,
        onKeyword: (value) => write({ q: value, page: undefined }),
        onPage: (next, size) => write({
          page: next === 1 ? undefined : String(next), size: size === 20 ? undefined : String(size),
        }),
      }} />
  </div>;
}
