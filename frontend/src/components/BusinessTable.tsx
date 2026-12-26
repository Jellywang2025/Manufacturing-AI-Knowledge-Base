import { ProTable, type ProColumns, type ProTableProps } from '@ant-design/pro-components';
import { Empty, Input, Skeleton } from 'antd';
import { useContext, useState, type ReactNode } from 'react';
import { useInRouterContext, useSearchParams } from 'react-router-dom';
import { RefreshPageContext } from '../lib/page-refresh';

type GridState = { page: number; size: number; keyword: string };
const initial: GridState = { page: 1, size: 20, keyword: '' };
const sizeOptions = [20, 50, 100];

type Props<Row extends object> = {
  id: string;
  rows: Row[];
  columns: ProColumns<Row>[];
  rowKey: keyof Row & string | ((row: Row) => string | number);
  onRefresh?: () => void | Promise<void>;
  empty?: string;
  className?: string;
  loading?: boolean;
  actions?: ProTableProps<Row, GridState>['tableAlertOptionRender'];
  selection?: ProTableProps<Row, GridState>['rowSelection'];
  onChange?: ProTableProps<Row, GridState>['onChange'];
  components?: ProTableProps<Row, GridState>['components'];
  columnsState?: ProTableProps<Row, GridState>['columnsState'];
  compact?: boolean;
  toolbar?: ReactNode[];
  remote?: {
    total: number; page: number; size: number; onPage: (page: number, size: number) => void;
    keyword?: string; onKeyword?: (keyword: string) => void; fixedSize?: boolean;
  };
  onFilter?: (row: Row, keyword: string) => boolean;
};

function DataGrid<Row extends object>({ rows, columns, rowKey, onRefresh, empty, className, loading, actions, selection,
  onChange, toolbar, remote, onFilter, components, columnsState, compact,
  state, change }: Props<Row> & { state: GridState; change: (state: GridState) => void }) {
  const reloadPage = useContext(RefreshPageContext);
  const query = remote ? '' : state.keyword.trim().toLocaleLowerCase();
  const visible = query ? rows.filter((row) => onFilter ? onFilter(row, query) :
    columns.some((column) => typeof column.dataIndex === 'string'
      && String(Reflect.get(row, column.dataIndex) ?? '').toLocaleLowerCase().includes(query))) : rows;
  const current = remote?.page ?? Math.min(state.page, Math.max(1, Math.ceil(visible.length / state.size)));
  const filter = remote ? remote.onKeyword : (keyword: string) => change({ ...state, keyword, page: 1 });
  const pageSize = remote?.size ?? state.size;
  if (loading && !remote) return <div role="status" aria-label="正在读取列表"><Skeleton active /></div>;

  return <ProTable<Row, GridState> className={`business-table ${className ?? ''}`}
    rowKey={rowKey} columns={columns} dataSource={visible} search={false} defaultSize="small" loading={loading}
    options={{
      density: true, setting: compact ? false : { draggable: true },
      reload: onRefresh || reloadPage ? () => { void (onRefresh ?? reloadPage)?.(); } : false,
    }}
    toolBarRender={() => [
      ...(toolbar ?? []),
      ...(filter ? [<Input.Search key="keyword" value={remote?.keyword ?? state.keyword} placeholder="筛选列表" allowClear
        aria-label="筛选列表" onChange={(event) => filter(event.target.value)} maxLength={remote ? 120 : undefined} />] : []),
    ]}
    rowSelection={selection}
    onChange={onChange}
    components={components}
    columnsState={columnsState}
    tableAlertOptionRender={actions}
    pagination={{
      current, pageSize, pageSizeOptions: sizeOptions,
      showSizeChanger: !remote?.fixedSize, showQuickJumper: true, total: remote?.total ?? visible.length,
      onChange: (page, size) => {
        const next = size === pageSize ? page : 1;
        if (remote) remote.onPage(next, size);
        else change({ ...state, page: next, size });
      },
    }}
    scroll={{ x: 'max-content' }} locale={{ emptyText: <Empty description={empty ?? '暂无记录'} /> }} />;
}

function UrlTable<Row extends object>(props: Props<Row>) {
  const [search, setSearch] = useSearchParams();
  const field = (name: string) => `${props.id}.${name}`;
  const page = Number(search.get(field('page')));
  const size = Number(search.get(field('size')));
  const state = {
    page: Number.isSafeInteger(page) && page > 0 ? page : initial.page,
    size: sizeOptions.includes(size) ? size : initial.size,
    keyword: search.get(field('q')) ?? '',
  };
  return <DataGrid {...props} state={state} change={(next) => {
    const params = new URLSearchParams(search);
    if (next.page === initial.page) params.delete(field('page')); else params.set(field('page'), String(next.page));
    if (next.size === initial.size) params.delete(field('size')); else params.set(field('size'), String(next.size));
    if (next.keyword) params.set(field('q'), next.keyword); else params.delete(field('q'));
    setSearch(params, { replace: true });
  }} />;
}

function LocalTable<Row extends object>(props: Props<Row>) {
  const [state, change] = useState(initial);
  return <DataGrid {...props} state={state} change={change} />;
}

export function BusinessTable<Row extends object>(props: Props<Row>) {
  const routed = useInRouterContext();
  if (props.remote) return <DataGrid {...props} state={initial} change={() => undefined} />;
  return routed ? <UrlTable {...props} /> : <LocalTable {...props} />;
}
