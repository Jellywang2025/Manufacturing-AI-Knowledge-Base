import { Select } from 'antd';
import type { ProColumns, ProTableProps } from '@ant-design/pro-components';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { BusinessTable } from '../../../components/BusinessTable';
import { Button, Feedback } from '../../../components/Controls';
import { ApiError, errorMessage, scopedSignal, type Api } from '../../../lib/api';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { overviewPath, type Overview } from '../api';

type Value = string | number | null | undefined;
type Direction = 'ascend' | 'descend';
type Column<Row> = {
  key: string;
  title: string;
  value: (row: Row) => Value;
  cell?: (row: Row) => ReactNode;
  numeric?: boolean;
};

type Filters<Row> = {
  label: string;
  options: readonly string[];
  values: (row: Row) => readonly string[];
};

type Props<Row extends object> = {
  id: string;
  api: Api;
  signal?: AbortSignal;
  data: Overview;
  selectRows: (overview: Overview) => Row[];
  rowKey: keyof Row & string;
  columns: Column<Row>[];
  filters?: Filters<Row>;
  empty: string;
  onRevoked: (message: string) => void;
};

const collator = new Intl.Collator('zh-CN', { numeric: true });
const decimal = /^([+-]?)(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/i;

function csvCell(value: Value, numeric: boolean) {
  let text = String(value ?? '');
  // 沿用审计导出的表格公式防护。经验证的数值保留数值格式。
  if (!(numeric && decimal.test(text))
      && (/^[\t\r\n]/.test(text) || /^[=+\-@]/.test(text.trimStart()))) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

function saveCsv<Row>(id: string, columns: Column<Row>[], rows: Row[]) {
  const header = columns.map(({ title }) => csvCell(title, false)).join(',');
  const body = rows.map((row) => columns.map(({ value, numeric }) => csvCell(value(row), Boolean(numeric))).join(','));
  const blob = new Blob(['\ufeff', [header, ...body].join('\r\n')], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = id === 'orders' ? '订单跟进.csv' : id === 'receivables' ? '回款催收.csv' : '合产工单.csv';
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function decimalParts(value: string | number) {
  const match = decimal.exec(String(value));
  if (!match) return undefined;
  const [, prefix, whole, fraction = '', exponent = '0'] = match;
  const significant = (whole + fraction).replace(/^0+/, '');
  return {
    sign: !significant ? 0 : prefix === '-' ? -1 : 1,
    magnitude: BigInt(exponent) + BigInt(significant.length - fraction.length),
    digits: significant.replace(/0+$/, ''),
  };
}

function compare(a: Value, b: Value, numeric?: boolean) {
  if (a == null || b == null) return a == null ? (b == null ? 0 : -1) : 1;
  if (!numeric) return collator.compare(String(a), String(b));
  const left = decimalParts(a);
  const right = decimalParts(b);
  if (!left || !right) return Number(Boolean(left)) - Number(Boolean(right));
  if (left.sign !== right.sign || left.sign === 0) return left.sign - right.sign;
  if (left.magnitude !== right.magnitude) return left.magnitude < right.magnitude ? -left.sign : left.sign;
  if (left.digits === right.digits) return 0;
  return left.digits < right.digits ? -left.sign : left.sign;
}

export function OverviewGrid<Row extends object>({
  id, api, signal, data, selectRows, rowKey, columns, filters, empty, onRevoked,
}: Props<Row>) {
  const [params, , setParams] = useOptionalSearch();
  const [exportError, setExportError] = useState<string>();
  const [exporting, setExporting] = useState(false);
  const exportRequest = useRef<AbortController>(null);
  useEffect(() => () => exportRequest.current?.abort(), [api]);

  const field = (name: string) => id + '.' + name;
  const term = (params.get(field('q')) ?? '').trim().toLocaleLowerCase();
  const selection = params.getAll(field('filter')).filter((value) => filters?.options.includes(value));
  const [sortColumn, direction] = (params.get(field('sort')) ?? '').split(':');
  const sort = columns.find(({ key }) => key === sortColumn);
  const order: Direction | null = direction === 'ascend' || direction === 'descend' ? direction : null;
  const urlSort = sort && order ? sort.key + ':' + order : '';
  const [tableSort, setTableSort] = useState<{ urlValue: string; pendingSort?: string; revision: number }>({
    urlValue: urlSort, revision: 0,
  });
  // ProTable 自己更新表内排序，路由稍后提交 URL。只有外部改写排序才需重建表头。
  if (tableSort.urlValue !== urlSort) setTableSort({
    urlValue: urlSort,
    revision: tableSort.pendingSort === urlSort ? tableSort.revision : tableSort.revision + 1,
  });
  function matchesKeyword(row: Row, query: string) {
    return columns.some(({ value }) => String(value(row) ?? '').toLocaleLowerCase().includes(query));
  }

  function filteredRows(source: Overview) {
    const rows = selectRows(source).filter((row) =>
      !selection.length || filters?.values(row).some((value) => selection.includes(value)));
    if (sort && order) rows.sort((a, b) => {
      const difference = compare(sort.value(a), sort.value(b), sort.numeric);
      return order === 'ascend' ? difference : -difference;
    });
    return rows;
  }

  const rows = filteredRows(data);
  const hasMatches = rows.some((row) => matchesKeyword(row, term));
  const gridColumns: ProColumns<Row>[] = columns.map(({ key, title, value, cell, numeric }) => ({
    key, title, dataIndex: key, sorter: true,
    defaultSortOrder: key === sort?.key ? order ?? undefined : undefined,
    align: numeric ? 'right' : undefined, ellipsis: !numeric,
    render: (_, row) => cell ? cell(row) : value(row) ?? '—',
  }));

  function setField(name: string, values: string[]) {
    const next = new URLSearchParams(params);
    next.delete(field('page'));
    next.delete(field(name));
    for (const value of values) next.append(field(name), value);
    setParams(next);
  }

  const sortRows: NonNullable<ProTableProps<Row, object>['onChange']> = (_, __, sorter, extra) => {
    if (extra.action !== 'sort') return;
    const current = Array.isArray(sorter) ? sorter[0] : sorter;
    const value = current?.order ? String(current.columnKey) + ':' + current.order : '';
    setTableSort((currentSort) => ({ ...currentSort, pendingSort: value }));
    setField('sort', value ? [value] : []);
  };

  async function exportMatches() {
    if (exportRequest.current) return;
    const controller = new AbortController();
    exportRequest.current = controller;
    const requestSignal = scopedSignal(signal, controller.signal);
    setExporting(true);
    setExportError(undefined);
    try {
      const current = await api<Overview>(overviewPath, { signal: requestSignal });
      requestSignal.throwIfAborted();
      const visible = filteredRows(current).filter((row) => matchesKeyword(row, term));
      if (visible.length) saveCsv(id, columns, visible);
      else setExportError('当前没有可导出的匹配记录。');
    } catch (error) {
      if (requestSignal.aborted) return;
      const message = errorMessage(error);
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) onRevoked(message);
      else setExportError(message);
    } finally {
      if (exportRequest.current === controller) exportRequest.current = null;
      if (!requestSignal.aborted) setExporting(false);
    }
  }

  return <div className="overview-table">
    <Feedback error={exportError} />
    <BusinessTable key={tableSort.revision} id={id} rows={rows} rowKey={rowKey} columns={gridColumns}
      empty={empty} onChange={sortRows} onFilter={matchesKeyword} toolbar={[
        filters && <Select key="filters" mode="multiple" allowClear maxTagCount="responsive" className="overview-filter"
          aria-label={filters.label} placeholder={filters.label} value={selection}
          options={filters.options.map((value) => ({ value, label: value }))}
          onChange={(values) => setField('filter', values)} />,
        <Button key="export" disabled={!hasMatches || exporting} onClick={() => void exportMatches()}>导出 CSV</Button>,
      ].filter(Boolean)} />
  </div>;
}
