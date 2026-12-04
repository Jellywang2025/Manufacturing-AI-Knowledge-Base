import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { MappingPage } from '../src/features/ontology/mapping/MappingPage';
import { endpoints, type Draft, type Join, type Source } from '../src/features/ontology/mapping/types';
import { ApiError, type Api } from '../src/lib/api';

const standard = {
  from_table: 'raw_work', from_column: 'sales_order_no',
  to_table: 'raw_sales', to_column: 'sales_order_no',
};
const manual = { ...standard, from_table: 'raw_notes' };
const self = { ...standard, to_table: 'raw_work' };
const book = (batch_id: number) => ({ batch_id, filename: 'orders.xlsx', sheet_name: '工单' });
const sources: Source[] = [
  { table_name: 'raw_work', columns: ['sales_order_no', 'work_order_no', '新版工单号'],
    excel_sources: [book(1), book(2), book(3)] },
  { table_name: 'raw_sales', columns: ['sales_order_no'], excel_sources: [] },
  { table_name: 'raw_notes', columns: ['sales_order_no'], excel_sources: [] },
];
const initial: Draft = {
  enabled_paths: ['direct', 'make_to_order', 'merged'],
  bindings: [
    { object: 'work_orders', kind: 'main', source: { table_name: 'raw_work' },
      fields: { sales_order_no: 'sales_order_no' } },
    { object: 'sales_orders', kind: 'main', source: { table_name: 'raw_sales' },
      fields: { sales_order_no: 'sales_order_no' } },
    { object: 'invoices', kind: 'main', source: { table_name: 'raw_notes' }, fields: {} },
  ],
  joins: [],
};

// 真鼠标与 React Flow 画布连接另在 Chrome 验收。这里从同一个画布回调覆盖草稿转换。
vi.mock('../src/features/ontology/mapping/MappingCanvas', () => ({
  default: ({ onJoin, onObject, onBind, onTable }: {
    onJoin: (join: Join) => void; onObject: (id: string) => void; onBind: (id: string, table: string) => void;
    onTable: (name: string) => void;
  }) => <>
    <button onClick={() => onJoin(standard)}>拖工单线</button>
    <button onClick={() => onJoin(manual)}>拖同名手工线</button>
    <button onClick={() => onJoin(self)}>拖同表同列</button>
    <button onClick={() => onObject('work_orders')}>打开生产工单</button>
    <button onClick={() => onObject('sales_orders')}>打开销售订单</button>
    <button onClick={() => onBind('sales_orders', 'raw_notes')}>拖销售订单到另一张表</button>
    <button onClick={() => onTable('raw_notes')}>查看另一张表</button>
    <button onClick={() => onTable('raw_work')}>返回同一张表</button>
  </>,
}));

function open(loadColumns?: (params: URLSearchParams) => Promise<string[]>, draft = initial) {
  const checked: Draft[] = [];
  const api: Api = async <T,>(path: string, options?: Parameters<Api>[1]) => {
    const version = { id: 1, created_by: 1, created_at: '2026-12-04T01:00:00Z', draft, yaml: '' };
    if (path === `${endpoints}/templates`) return {
      paths: [{ code: 'make_to_order', name: '按单生产' }, { code: 'merged', name: '合并生产' }],
      objects: [{ code: 'work_orders', name: '生产工单', fields: [
        { code: 'sales_order_no', name: '销售订单号' }, { code: 'work_order_no', name: '工单号' },
      ] }, { code: 'sales_orders', name: '销售订单', supports_detail: true,
        fields: [{ code: 'sales_order_no', name: '销售单据号' }] }],
    } as T;
    if (path === `${endpoints}/sources`) return sources as T;
    if (path === `${endpoints}/versions`) return [version] as T;
    if (path === `${endpoints}/versions/1`) return version as T;
    if (path === `${endpoints}/validate`) {
      checked.push(options?.body as Draft);
      return { valid: true, coverage: { mapped: 2, required: 2 }, issues: [] } as T;
    }
    if (path.startsWith(`${endpoints}/sources/columns?`) && loadColumns) {
      return await loadColumns(new URLSearchParams(path.split('?')[1])) as T;
    }
    throw new Error(path);
  };
  const view = render(<MemoryRouter><MappingPage api={api} hasWorkspace canEdit /></MemoryRouter>);
  return { user: userEvent.setup(), checked, view };
}

test('拖标准线须先确认范围，取消无改动，同端点可保留两种范围和独立修改', async () => {
  const { user, checked } = open();
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  const dragStandard = await screen.findByRole('button', { name: '拖工单线' });
  const { getByRole, getAllByRole } = within(screen.getByRole('region', { name: '对单键设置' }));
  await user.click(dragStandard);
  let dialog = within(screen.getByRole('dialog', { name: '确认对单键适用路径' }));
  expect(dialog.getByLabelText('适用路径')).toHaveValue('make_to_order');
  await user.click(dialog.getByRole('button', { name: '取消' }));
  expect(screen.queryByText('raw_work.sales_order_no → raw_sales.sales_order_no')).toBeNull();
  await user.click(dragStandard);
  dialog = within(screen.getByRole('dialog'));
  await user.click(dialog.getByRole('button', { name: '添加对单键' }));
  expect(getByRole('listitem')).toHaveTextContent('仅按单生产');
  await user.click(dragStandard);
  dialog = within(screen.getByRole('dialog'));
  await user.selectOptions(dialog.getByLabelText('适用路径'), '');
  await user.click(dialog.getByRole('button', { name: '添加对单键' }));
  expect(getAllByRole('listitem')).toHaveLength(2);
  await user.click(screen.getByRole('button', { name: '拖同名手工线' }));
  expect(screen.queryByRole('dialog')).toBeNull();
  const manualRow = getAllByRole('listitem').find((row) => row.textContent?.includes('raw_notes'))!;
  expect(manualRow).toHaveTextContent('所有记录');
  const standardRow = getAllByRole('listitem').find((row) => row.textContent?.includes('仅按单生产'))!;
  await user.click(within(standardRow).getByRole('button', { name: '修改' }));
  await user.click(getByRole('button', { name: '取消' }));
  expect(getAllByRole('listitem')).toHaveLength(3);
  await waitFor(() => expect(checked.at(-1)?.joins).toEqual([
    { ...standard, path: 'make_to_order' }, { ...standard, path: null }, { ...manual, path: null },
  ]));
});

test('批次列在下拉、同名匹配和对单键一致，迟到返回不会把旧列放回', async () => {
  let releaseOld!: (columns: string[]) => void;
  let archiveMissing = false;
  const old = new Promise<string[]>((resolve) => { releaseOld = resolve; });
  const columns = vi.fn(async (params: URLSearchParams) => {
    expect(params.get('table_name')).toBe('raw_work');
    expect(params.get('sheet_name')).toBe('工单');
    if (params.get('batch_id') === '1' && !archiveMissing) return old;
    if (params.get('batch_id') === '2') return ['新版工单号'];
    throw new ApiError(422, '无法核实该批次的原始表头，请检查落仓归档');
  });
  const { user } = open(columns);
  await user.click(await screen.findByRole('button', { name: '打开生产工单' }));
  expect(columns).not.toHaveBeenCalled();
  const editor = within(screen.getByRole('region', { name: '字段绑定' }));
  const source = editor.getByLabelText('落仓来源');
  const sales = within(editor.getByLabelText('销售订单号'));
  const work = editor.getByLabelText('工单号');
  await user.selectOptions(source, '1');
  expect(editor.getByRole('button', { name: '匹配同名列' })).toBeDisabled();
  await user.selectOptions(source, '2');
  expect(await sales.findByRole('option', { name: 'sales_order_no（列已缺失）' })).toBeDisabled();
  expect(within(work).queryByRole('option', { name: 'work_order_no' })).toBeNull();
  await act(async () => releaseOld(['sales_order_no', 'work_order_no']));
  expect(within(work).queryByRole('option', { name: 'work_order_no' })).toBeNull();
  await user.click(editor.getByRole('button', { name: '匹配同名列' }));
  expect(work).toHaveValue('');
  await user.selectOptions(work, '新版工单号');
  await user.click(screen.getByRole('button', { name: '对单键' }));
  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  await user.selectOptions(joins.getByLabelText('起点表'), 'raw_work');
  const origins = within(joins.getByLabelText('起点列'));
  expect(origins.getByRole('option', { name: '新版工单号' })).toBeEnabled();
  expect(origins.queryByRole('option', { name: 'work_order_no' })).toBeNull();
  await user.click(screen.getByRole('button', { name: '表与字段' }));
  const reopenedSource = screen.getByRole('combobox', { name: '落仓来源' });
  const reopenedWork = within(screen.getByRole('combobox', { name: '工单号' }));
  await user.selectOptions(reopenedSource, '1');
  expect(await reopenedWork.findByRole('option', { name: '新版工单号（列已缺失）' })).toBeDisabled();
  expect(reopenedWork.getByRole('option', { name: 'work_order_no' })).toBeEnabled();
  await user.selectOptions(reopenedSource, '3');
  expect(await screen.findByRole('alert')).toHaveTextContent('无法核实该批次的原始表头');
  expect(screen.queryByRole('option', { name: 'work_order_no' })).toBeNull();
  archiveMissing = true;
  await user.selectOptions(reopenedSource, '1');
  expect(await reopenedWork.findByRole('option', { name: '新版工单号（无法核实）' })).toBeDisabled();
  expect(reopenedWork.queryByRole('option', { name: 'work_order_no' })).toBeNull();
  await user.selectOptions(reopenedSource, '');
  expect(reopenedWork.getByRole('option', { name: 'work_order_no' })).toBeEnabled();
  expect(reopenedWork.getByRole('option', { name: '新版工单号' })).toBeEnabled();
});

test('同表不同绑定不能借列，标准线可从实际绑定确认共享键的范围', async () => {
  const draft: Draft = {
    ...initial,
    bindings: initial.bindings.map((binding) => {
      if (binding.object === 'work_orders') {
        return { ...binding, source: { table_name: 'raw_work', batch_id: 2, sheet_name: '工单' } };
      }
      if (binding.object === 'invoices') {
        return { ...binding, source: { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' } };
      }
      return binding;
    }),
  };
  const { user } = open(async (params) => params.get('batch_id') === '2'
    ? ['新版工单号'] : ['sales_order_no', 'work_order_no'], draft);
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  let joins = within(screen.getByRole('region', { name: '对单键设置' }));
  await user.selectOptions(joins.getByLabelText('起点表'), 'raw_work');
  let origin = within(joins.getByLabelText('起点列'));
  expect(await origin.findByRole('option', { name: '新版工单号' })).toBeEnabled();
  expect(origin.getByRole('option', { name: 'work_order_no' })).toBeEnabled();
  expect(origin.queryByRole('option', { name: 'sales_order_no' })).toBeNull();
  await user.click(screen.getByRole('button', { name: '表与字段' }));
  await user.click(await screen.findByRole('button', { name: '打开生产工单' }));
  await user.selectOptions(screen.getByRole('combobox', { name: '落仓来源' }), '3');
  await user.click(screen.getByRole('button', { name: '对单键' }));
  joins = within(screen.getByRole('region', { name: '对单键设置' }));
  await user.selectOptions(joins.getByLabelText('起点表'), 'raw_work');
  origin = within(joins.getByLabelText('起点列'));
  expect(await origin.findByRole('option', { name: 'sales_order_no' })).toBeEnabled();
  expect(origin.queryByRole('option', { name: 'work_order_no' })).toBeNull();
  await user.click(screen.getByRole('button', { name: '拖工单线' }));
  const dialog = within(screen.getByRole('dialog'));
  expect(dialog.getByLabelText('适用路径')).toHaveValue('make_to_order');
  expect(dialog.getByRole('option', { name: '所有记录' })).toBeDisabled();
  await user.click(dialog.getByRole('button', { name: '添加对单键' }));
  expect(joins.getByRole('listitem')).toHaveTextContent('仅按单生产');
});

test('另一个对象的缺列不屏蔽标准线实际来源已有的列', async () => {
  const draft: Draft = {
    ...initial,
    bindings: initial.bindings.map((binding) => {
      if (binding.object !== 'work_orders' && binding.object !== 'invoices') return binding;
      return {
        ...binding, fields: { sales_order_no: 'sales_order_no' },
        source: { table_name: 'raw_work', batch_id: binding.object === 'work_orders' ? 1 : 2, sheet_name: '工单' },
      };
    }),
  };
  const { user } = open(async (params) =>
    params.get('batch_id') === '1' ? ['sales_order_no'] : ['新版工单号'], draft);
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  await user.selectOptions(joins.getByLabelText('起点表'), 'raw_work');
  const origin = within(joins.getByLabelText('起点列'));
  expect(await origin.findByRole('option', { name: 'sales_order_no' })).toBeEnabled();
  await user.click(screen.getByRole('button', { name: '拖工单线' }));
  const dialog = within(screen.getByRole('dialog'));
  expect(dialog.getByLabelText('适用路径')).toHaveValue('make_to_order');
  expect(dialog.getByRole('option', { name: '所有记录' })).toBeDisabled();
});

function sharedProductionTable(currentOrderColumn: string, saved: Join[] = []): Draft {
  const work = initial.bindings[0];
  return {
    ...initial, joins: saved,
    bindings: [
      { ...work, source: { table_name: 'raw_work', batch_id: 2, sheet_name: '工单' },
        fields: { sales_order_no: currentOrderColumn } },
      ...initial.bindings.slice(1),
      { object: 'production_allocations', kind: 'bridge',
        source: { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' },
        fields: { sales_order_no: 'sales_order_no' } },
    ],
  };
}

test('同一物理端点可以独立确认两个有效的标准范围', async () => {
  const { user, checked } = open(async () => ['sales_order_no'], sharedProductionTable('sales_order_no'));
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  const drag = await screen.findByRole('button', { name: '拖工单线' });
  for (const scope of ['merged', 'make_to_order']) {
    await user.click(drag);
    const dialog = within(screen.getByRole('dialog'));
    await user.selectOptions(dialog.getByLabelText('适用路径'), scope);
    await user.click(dialog.getByRole('button', { name: '添加对单键' }));
  }
  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  const merged = joins.getByText('仅合并生产').closest('li')!;
  await user.click(within(merged).getByRole('button', { name: '修改' }));
  expect(joins.getByLabelText('适用路径')).toHaveValue('merged');
  await user.click(joins.getByRole('button', { name: '保存对单键' }));
  await waitFor(() => expect(checked.at(-1)?.joins).toEqual(expect.arrayContaining([
    { ...standard, path: 'merged' }, { ...standard, path: 'make_to_order' },
  ])));
});

test('已保存标准线从其它范围的批次找不到它的原列时显示缺列并可修正', async () => {
  const { user, checked } = open(async (params) =>
    params.get('batch_id') === '1' ? ['sales_order_no'] : ['新版工单号'],
  sharedProductionTable('新版工单号', [{ ...standard, path: 'make_to_order' }]));
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  expect(await joins.findByText('列已缺失')).toBeVisible();
  await user.click(joins.getByRole('button', { name: '修改' }));
  const origin = joins.getByLabelText('起点列');
  expect(within(origin).getByRole('option', { name: 'sales_order_no（列已缺失）' })).toBeDisabled();
  await user.selectOptions(origin, '新版工单号');
  expect(joins.getByLabelText('适用路径')).toHaveValue('make_to_order');
  await user.click(joins.getByRole('button', { name: '保存对单键' }));
  expect(joins.queryByText('列已缺失')).toBeNull();
  await waitFor(() => expect(checked.at(-1)?.joins).toEqual([
    { ...standard, from_column: '新版工单号', path: 'make_to_order' },
  ]));
});

test('合产线按工单或订单实际对应的另一端核对列，不能混接两条标准关系', async () => {
  const allocation = { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' };
  const work = { table_name: 'raw_sales', batch_id: 2, sheet_name: '工单' };
  const sales = { table_name: 'raw_sales', batch_id: 3, sheet_name: '工单' };
  const stale: Join = {
    from_table: 'raw_work', from_column: '工单键', to_table: 'raw_sales', to_column: '旧编号', path: 'merged',
  };
  const draft: Draft = {
    ...initial,
    joins: [stale],
    bindings: [
      { object: 'production_allocations', kind: 'bridge', source: allocation,
        fields: { work_order_no: '工单键', sales_order_no: '销售键' } },
      { object: 'work_orders', kind: 'main', source: work, fields: { work_order_no: '新编号' } },
      { object: 'sales_orders', kind: 'main', source: sales, fields: { sales_order_no: '旧编号' } },
    ],
  };
  const batchColumns = { '1': ['工单键', '销售键'], '2': ['新编号'], '3': ['旧编号'] };
  const { user, checked } = open(async (params) =>
    batchColumns[params.get('batch_id') as keyof typeof batchColumns], draft);
  await user.click(await screen.findByRole('button', { name: '对单键' }));
  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  expect(await joins.findByText('列已缺失')).toBeVisible();
  await user.click(joins.getByRole('button', { name: '修改' }));
  const target = joins.getByLabelText('匹配列');
  expect(within(target).getByRole('option', { name: '旧编号（列已缺失）' })).toBeDisabled();
  await user.selectOptions(target, '新编号');
  await user.click(joins.getByRole('button', { name: '保存对单键' }));
  await waitFor(() => expect(checked.at(-1)?.joins).toEqual([{ ...stale, to_column: '新编号' }]));
});

test('同对象同表的主从绑定按各自批次选择并独立改列', async () => {
  const draft: Draft = {
    ...initial,
    bindings: [
      { object: 'sales_orders', kind: 'main', source: { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' },
        fields: { sales_order_no: '主订单号' } },
      { object: 'sales_orders', kind: 'detail', source: { table_name: 'raw_work', batch_id: 2, sheet_name: '工单' },
        fields: { sales_order_no: '旧明细订单号' } },
    ],
  };
  const { user, checked } = open(async (params) =>
    params.get('batch_id') === '1' ? ['主订单号'] : ['明细订单号'], draft);
  await user.click(await screen.findByRole('button', { name: '打开销售订单' }));
  const editor = within(screen.getByRole('region', { name: '字段绑定' }));
  expect(editor.getByLabelText('落仓来源')).toHaveValue('1');
  await user.click(editor.getByRole('button', { name: /从表.*批次 2/ }));
  expect(editor.getByLabelText('落仓来源')).toHaveValue('2');
  const field = editor.getByLabelText('销售单据号');
  expect(await within(field).findByRole('option', { name: '旧明细订单号（列已缺失）' })).toBeDisabled();
  expect(within(field).queryByRole('option', { name: '主订单号' })).toBeNull();
  await user.selectOptions(field, '明细订单号');
  await user.click(editor.getByRole('button', { name: /主表.*批次 1/ }));
  expect(field).toHaveValue('主订单号');
  await waitFor(() => expect(checked.at(-1)?.bindings).toEqual([
    draft.bindings[0], { ...draft.bindings[1], fields: { sales_order_no: '明细订单号' } },
  ]));
  await user.click(editor.getByRole('button', { name: /从表.*批次 2/ }));
  await user.click(screen.getByRole('button', { name: '查看另一张表' }));
  await user.click(screen.getByRole('button', { name: '返回同一张表' }));
  expect(editor.getByLabelText('落仓来源')).toHaveValue('2');
  await user.click(screen.getByRole('button', { name: '拖销售订单到另一张表' }));
  expect(editor.getByRole('button', { name: /主表.*raw_work/ })).toBeVisible();
  expect(editor.getByRole('button', { name: /从表.*raw_notes/ })).toHaveAttribute('aria-pressed', 'true');
  await waitFor(() => expect(checked.at(-1)?.bindings).toEqual([
    draft.bindings[0], { ...draft.bindings[1], source: { table_name: 'raw_notes' }, fields: {} },
  ]));
});

test('同一批次的默认工作表与明确工作表可手工对单，同表同列只允许标准范围', async () => {
  const aliased: Draft = {
    ...initial,
    bindings: initial.bindings.map((binding) => {
      if (binding.object === 'work_orders') {
        return { ...binding, source: { table_name: 'raw_work', batch_id: 1 } };
      }
      if (binding.object === 'invoices') {
        return { ...binding, source: { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' } };
      }
      return binding;
    }),
  };
  const first = open(async () => ['sales_order_no'], aliased);
  await first.user.click(await screen.findByRole('button', { name: '对单键' }));
  await first.user.click(await screen.findByRole('button', { name: '拖工单线' }));
  const modal = within(screen.getByRole('dialog'));
  expect(modal.getByRole('option', { name: '所有记录' })).toBeEnabled();
  await first.user.click(modal.getByRole('button', { name: '取消' }));

  const joins = within(screen.getByRole('region', { name: '对单键设置' }));
  await first.user.selectOptions(joins.getByLabelText('起点表'), 'raw_work');
  await first.user.selectOptions(joins.getByLabelText('起点列'), 'sales_order_no');
  await first.user.selectOptions(joins.getByLabelText('匹配表'), 'raw_work');
  await first.user.selectOptions(joins.getByLabelText('匹配列'), 'sales_order_no');
  expect(joins.getByRole('button', { name: '添加对单键' })).toBeDisabled();
  first.view.unmount();

  const shared = { ...aliased, bindings: aliased.bindings.map((binding) => binding.object === 'sales_orders'
    ? { ...binding, source: { table_name: 'raw_work', batch_id: 1, sheet_name: '工单' } } : binding) };
  const second = open(async () => ['sales_order_no'], shared);
  await second.user.click(await screen.findByRole('button', { name: '对单键' }));
  await second.user.click(await screen.findByRole('button', { name: '拖同表同列' }));
  const scoped = within(screen.getByRole('dialog'));
  expect(scoped.getByLabelText('适用路径')).toHaveValue('make_to_order');
  expect(scoped.getByRole('option', { name: '所有记录' })).toBeDisabled();
  await second.user.click(scoped.getByRole('button', { name: '添加对单键' }));
  await waitFor(() => expect(second.checked.at(-1)?.joins).toEqual([{ ...self, path: 'make_to_order' }]));
});
