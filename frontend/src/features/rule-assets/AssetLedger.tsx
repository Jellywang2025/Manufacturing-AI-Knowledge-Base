import type { ProColumns } from '@ant-design/pro-components';
import { Alert, DatePicker, Select, Space } from 'antd';
import { useState, type Key, type ReactNode } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import type { Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { statusNames, type Page } from './api';

export function AssetLedger<Row extends { id?: number } | { asset_id: number }>({ api, path, name, columns, revision, refresh,
  statuses, toolbar = [], remoteSearch = true, selection, rowKey,
}: {
  api: Api; path: string; name: string; columns: ProColumns<Row>[]; revision: number; refresh: () => void;
  statuses?: string[]; toolbar?: ReactNode[]; remoteSearch?: boolean;
  rowKey?: (row: Row) => number;
  selection?: { selectedRowKeys: number[]; preserveSelectedRowKeys: boolean; onChange: (ids: Key[]) => void };
}) {
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(20);
  const [keyword, search] = useState('');
  const [status, selectStatus] = useState<string>();
  const [from, setFrom] = useState<string>();
  const [to, setTo] = useState<string>();
  const params = new URLSearchParams({
    limit: String(size), offset: String((page - 1) * size),
  });
  if (keyword.trim()) params.set('q', keyword.trim());
  if (status) params.set('status', status);
  if (from) params.set('from', from + 'T00:00:00+08:00');
  if (to) params.set('to', to + 'T23:59:59.999999+08:00');
  const resource = useResource<Page<Row>>(api, `${path}${path.includes('?') ? '&' : '?'}${params}`,
    revision, false, true);
  return <div className="rule-ledger">
    <Space wrap className="rule-ledger-filters">
      {statuses && <Select allowClear aria-label="筛选状态" placeholder="全部状态" value={status}
        options={statuses.map((value) => ({ value, label: statusNames[value] ?? value }))}
        onChange={(value) => { setPage(1); selectStatus(value); }} />}
      <DatePicker allowClear placeholder="开始日期" aria-label="开始日期"
        disabledDate={(value) => Boolean(to && value.format('YYYY-MM-DD') > to)}
        onChange={(value) => { setPage(1); setFrom(value?.format('YYYY-MM-DD')); }} />
      <DatePicker allowClear placeholder="结束日期" aria-label="结束日期"
        disabledDate={(value) => Boolean(from && value.format('YYYY-MM-DD') < from)}
        onChange={(value) => { setPage(1); setTo(value?.format('YYYY-MM-DD')); }} />
    </Space>
    {resource.error ? <Alert type="error" showIcon message={resource.error} />
      : <BusinessTable<Row> id={name} rowKey={rowKey ?? ((row) => 'id' in row ? row.id ?? 0 : 0)}
        rows={resource.value?.items ?? []} columns={columns} compact
        onRefresh={refresh} loading={resource.pending} toolbar={toolbar} selection={selection}
        remote={{
          total: resource.value?.total ?? 0, page, size, keyword,
          onKeyword: remoteSearch ? (value) => { setPage(1); search(value); } : undefined,
          onPage: (next, nextSize) => { setPage(next); setSize(nextSize); },
        }} />}
  </div>;
}
