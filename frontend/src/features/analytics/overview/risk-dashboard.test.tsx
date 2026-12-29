import { focusManager, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { ApiError, type Api } from '../../../lib/api';
import { BrowserSearchProvider } from '../../../lib/use-optional-search';
import { makeQueryClient } from '../../../lib/use-resource';
import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import type { Overview } from '../api';
import { OverviewPage } from './OverviewPage';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const delayed = Array.from({ length: 26 }, (_, index) => ({
  sales_order_no: index === 25 ? ' =ORDER()' : String(index).padStart(4, '0'),
  labels: ['已确认延期' as const], promised_date: '2026-12-10', order_quantity: 100,
  unshipped_quantity: index + 1, shipments: [],
}));
const available = {
  priority: 'order_first', warning_days: 7, mapping_version_id: 3, ruling_version_id: 4,
  orders: [...delayed, { ...delayed[0], sales_order_no: 'ON-TIME-0007', labels: [] }],
  receivables: [], work_orders: [],
  kpis: {
    confirmed_delayed_order_count: 26, confirmed_overdue_amount: '12345.67',
    insufficient_evidence_amount: null, unallocated_production_quantity: '17.50',
  },
} satisfies Overview;

function OverviewAddress() {
  return <output aria-label="概览来向">{useLocation().search}</output>;
}

function setup(data: Overview, path = '/analysis/overview', api: Api = async <T,>() => data as T) {
  return <MemoryRouter initialEntries={[path]}><BrowserSearchProvider><WorkbenchTheme>
    <Link to="/analysis/overview">经营预警概览菜单</Link>
    <OverviewAddress />
    <OverviewPage api={api} token="" workspaceId={1} logout={() => undefined}
      canRead canConfigure={false} />
  </WorkbenchTheme></BrowserSearchProvider></MemoryRouter>;
}

const sameNumberReceipt = {
  id: '合同-同号/批次1', contract_no: 'HX-HT002', status: '已结清' as const,
  due_date: '2026-12-01', trigger_date: null, payment_node: null, missing_items: [], paid_amount: '12800.50',
  outstanding_amount: '0.00', prepayment_status: null, can_supplement: false, source: null,
};
const linkedReceipt = {
  ...sameNumberReceipt, id: '合同-同号/批次2', status: null, paid_amount: '67300.25', outstanding_amount: '301200.15',
};
const linkedAddress = '/analysis/overview?' + new URLSearchParams({ workspace: '1', receivable_id: linkedReceipt.id });

test('KPI 表示服务端值，订单深链精确打开没有跟进标签的记录', async () => {
  render(setup(available, '/analysis/overview?sales_order_no=ON-TIME-0007'));
  expect(await screen.findByRole('button', { name: /已确认逾期总额.*12345\.67.*元/ })).toBeVisible();
  expect(screen.getByRole('button', { name: /合产未分配件数.*17\.50.*件/ })).toBeVisible();
  const dialog = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
  expect(dialog.getByRole('heading', { name: '订单 ON-TIME-0007' })).toBeVisible();
  expect(dialog.queryByRole('link', { name: '查看关联合同原文' })).not.toBeInTheDocument();
});

test('回款待办按原单键直达详情并区分同号合同', async () => {
  const regular = { ...available, receivables: [sameNumberReceipt] };
  const api = vi.fn(async (path: string) => path === '/analysis/overview?' + new URLSearchParams({ receivable_id: linkedReceipt.id })
    ? { ...regular, target_receivable: linkedReceipt } : regular);
  render(setup(regular, linkedAddress, api as unknown as Api));
  const dialog = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
  expect(dialog.getByRole('heading', { name: '合同 HX-HT002' })).toBeVisible();
  expect(dialog.getByText('67300.25 元')).toBeVisible();
  expect(dialog.queryByText('12800.50 元')).toBeNull();
  const list = within(screen.getByRole('region', { name: '回款催收' }));
  expect(list.getAllByRole('button', { name: 'HX-HT002' })).toHaveLength(1);
  expect(list.queryByText('301200.15 元')).toBeNull();
  await userEvent.setup().click(dialog.getByRole('button', { name: '关闭' }));
  expect(screen.queryByRole('dialog', { name: '经营单据明细' })).toBeNull();
  expect(screen.getByLabelText('概览来向').textContent).toBe('?workspace=1');
});

test('回款待办重新核权失去原单时，关闭旧金额且保留正常概览', async () => {
  const regular = { ...available, receivables: [sameNumberReceipt] };
  const api = vi.fn().mockResolvedValueOnce({ ...regular, target_receivable: linkedReceipt }).mockResolvedValue(regular);
  render(<QueryClientProvider client={makeQueryClient()}>{setup(regular, linkedAddress, api as Api)}</QueryClientProvider>);
  try {
    expect(await screen.findByText('67300.25 元')).toBeVisible();
    act(() => focusManager.setFocused(false));
    act(() => focusManager.setFocused(true));
    expect(await screen.findByText('当前范围内无法查看指定回款原单。')).toBeVisible();
    expect(screen.queryByText('67300.25 元')).toBeNull();
    expect(screen.queryByRole('dialog', { name: '经营单据明细' })).toBeNull();
    expect(screen.getByRole('region', { name: '回款催收' })).toBeVisible();
  } finally {
    act(() => focusManager.setFocused(undefined));
  }
});

test('回款待办的企业空间不匹配时不读取详情', async () => {
  const api = vi.fn().mockResolvedValue(available);
  render(setup(available, '/analysis/overview?workspace=2&receivable_id=HX-HT002', api as Api));
  expect(screen.getByText('无法访问链接指定的企业工作空间')).toBeVisible();
  expect(api).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog', { name: '经营单据明细' })).toBeNull();
});

test('金额按十进制尾数升降序排序并导出跨页匹配行', async () => {
  const capture = vi.fn<(blob: Blob) => string>(() => 'blob:test-precise');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const ascending = Array.from({ length: 24 }, (_, index) => index + 1);
  const descending = [...ascending].reverse();
  const amount = (cents: number) => '10000000000000000.' + String(cents).padStart(2, '0');
  const order = [2, 1, ...ascending.slice(2)];
  const records = order.map((cents) => ({
    id: `REC-${cents}`, contract_no: `REC-${cents}`, status: '已确认逾期' as const,
    due_date: null, payment_node: null, trigger_date: null, missing_items: [], paid_amount: null,
    outstanding_amount: amount(cents),
    prepayment_status: null, can_supplement: false, source: null,
  }));
  render(setup({ ...available, receivables: records }));
  const user = userEvent.setup();
  const list = within(await screen.findByRole('region', { name: '回款催收' }));
  const header = list.getByRole('columnheader', { name: /未收/ });
  const visibleNumbers = () => list.getAllByRole('row').flatMap((row) => {
    const contract = within(row).queryByRole('button', { name: /^REC-\d+$/ });
    return contract ? [contract.textContent] : [];
  });
  async function expectExport(call: number, expected: number[]) {
    await user.click(list.getByRole('button', { name: '导出 CSV' }));
    await waitFor(() => expect(capture).toHaveBeenCalledTimes(call));
    const csv = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(capture.mock.calls[call - 1][0]);
    });
    expect(csv.split('\r\n').slice(1)).toEqual(expected.map((cents) =>
      `"REC-${cents}","","${amount(cents)}","已确认逾期"`,
    ));
  }
  await user.click(header);
  expect(header).toHaveAttribute('aria-sort', 'ascending');
  expect(header).toHaveFocus();
  expect(visibleNumbers()).toEqual(ascending.slice(0, 20).map((cents) => `REC-${cents}`));
  expect(list.queryByRole('button', { name: 'REC-24' })).not.toBeInTheDocument();
  await expectExport(1, ascending);
  await user.click(header);
  expect(header).toHaveAttribute('aria-sort', 'descending');
  expect(header).toHaveFocus();
  expect(visibleNumbers()).toEqual(descending.slice(0, 20).map((cents) => `REC-${cents}`));
  expect(list.queryByRole('button', { name: 'REC-1' })).not.toBeInTheDocument();
  await expectExport(2, descending);
});

test('同页入口清除 URL 排序后表头、行序和导出同时恢复', async () => {
  let downloaded: Blob | undefined;
  const capture = vi.fn((blob: Blob) => { downloaded = blob; return 'blob:test-reset'; });
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  render(setup(available, '/analysis/overview?orders.sort=unshipped_quantity%3Adescend'));
  const user = userEvent.setup();
  const list = within(await screen.findByRole('region', { name: '订单跟进' }));
  const header = list.getByRole('columnheader', { name: /未发件数/ });
  expect(header).toHaveAttribute('aria-sort', 'descending');
  expect(list.getAllByRole('row')[1]).toHaveTextContent('=ORDER()');
  await user.click(screen.getByRole('link', { name: '经营预警概览菜单' }));
  expect(list.getByRole('columnheader', { name: /未发件数/ })).not.toHaveAttribute('aria-sort');
  expect(list.getAllByRole('row')[1]).toHaveTextContent('0000');
  await user.click(list.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(capture).toHaveBeenCalledTimes(1));
  const csv = await new Promise<string>((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(downloaded!);
  });
  expect(csv.split('\r\n')[1]).toMatch(/^"0000",/);
});

test.each([401, 403])('导出前重新读取授权，撤权后不下载旧表格或保留可见订单 %s', async (status) => {
  const capture = vi.fn();
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  const api = vi.fn().mockResolvedValueOnce(available).mockRejectedValueOnce(new ApiError(status, '此经营预警权限已收回'));
  render(setup(available, '/analysis/overview', api as Api));
  const user = userEvent.setup();
  const list = within(await screen.findByRole('region', { name: '订单跟进' }));
  expect(list.getByRole('button', { name: '0000' })).toBeVisible();
  await user.click(list.getByRole('button', { name: '导出 CSV' }));
  expect(await screen.findByText('此经营预警权限已收回')).toBeVisible();
  expect(screen.queryByRole('button', { name: '0000' })).not.toBeInTheDocument();
  expect(capture).not.toHaveBeenCalled();
});

test('导出 KPI 与搜索交集的跨页行，按当前排序并排除隐藏字段', async () => {
  let downloaded: Blob | undefined;
  const capture = vi.fn((blob: Blob) => { downloaded = blob; return 'blob:test-download'; });
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  render(setup(available));
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: /已确认延期单数.*26.*单/ }));
  const list = within(screen.getByRole('region', { name: '订单跟进' }));
  await user.click(list.getByRole('columnheader', { name: /未发件数/ }));
  expect(list.getByRole('columnheader', { name: /未发件数/ })).toHaveAttribute('aria-sort', 'ascending');
  await user.click(list.getByRole('columnheader', { name: /未发件数/ }));
  expect(list.getByRole('columnheader', { name: /未发件数/ })).toHaveAttribute('aria-sort', 'descending');
  await user.click(list.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(capture).toHaveBeenCalledTimes(1));
  function readDownload() {
    return new Promise<string>((resolve) => {
      const file = new FileReader();
      file.onload = () => resolve(String(file.result));
      file.readAsText(downloaded!);
    });
  }
  const csv = await readDownload();
  expect(csv.trim().split('\r\n')).toHaveLength(27);
  expect(csv.split('\r\n')[1]).toContain("' =ORDER()");
  expect(csv).not.toContain('ON-TIME-0007');
  expect(csv).not.toContain('shipments');
  fireEvent.change(list.getByLabelText('筛选列表'), { target: { value: '001' } });
  await user.click(list.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(capture).toHaveBeenCalledTimes(2));
  const filtered = await readDownload();
  expect(filtered.trim().split('\r\n').slice(1).map((row) => row.split('","')[0].slice(1))).toEqual([
    '0019', '0018', '0017', '0016', '0015', '0014', '0013', '0012', '0011', '0010', '0001',
  ]);
});


test.each([false, true])('导出拿到最新范围后同步 KPI、列表、已打开单据和来向，空范围为 %s', async (empty) => {
  const retained = delayed[1];
  const latest = {
    ...available, warning_days: 12, orders: empty ? [] : [retained],
    kpis: {
      confirmed_delayed_order_count: empty ? 0 : 1, confirmed_overdue_amount: '12.50',
      insufficient_evidence_amount: null, unallocated_production_quantity: '0',
    },
  } satisfies Overview;
  const download = vi.fn(() => 'blob:test-narrowed');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: download, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const api = vi.fn().mockResolvedValueOnce(available).mockResolvedValue(latest);
  render(setup(available, '/analysis/overview?sales_order_no=0000&orders.sort=unshipped_quantity%3Adescend', api as Api));
  const user = userEvent.setup();
  expect(await screen.findByRole('heading', { name: '订单 0000' })).toBeVisible();
  expect(screen.getByRole('button', { name: /已确认延期单数.*26.*单/ })).toBeVisible();
  const list = within(screen.getByRole('region', { name: '订单跟进' }));
  await user.click(list.getByRole('button', { name: '导出 CSV' }));
  expect(await screen.findByRole('button', { name: /已确认逾期总额.*12\.50.*元/ })).toBeVisible();
  expect(screen.getByText(/提前 12 天预警/)).toBeVisible();
  await waitFor(() => expect(screen.getByLabelText('概览来向')).not.toHaveTextContent('sales_order_no'));
  expect(screen.queryByRole('dialog', { name: '经营单据明细' })).not.toBeInTheDocument();
  expect(list.queryByRole('button', { name: '0000' })).not.toBeInTheDocument();
  expect(list.getByRole('columnheader', { name: /未发件数/ })).toHaveAttribute('aria-sort', 'descending');
  if (empty) expect(download).not.toHaveBeenCalled();
  else {
    expect(list.getByRole('button', { name: '0001' })).toBeVisible();
    expect(download).toHaveBeenCalledTimes(1);
  }
});

test.each([false, true])('概览刷新以新范围清理选中项，导出时拦晚到旧范围为 %s', async (race) => {
  let deliverStale: (value: Overview) => void = () => { throw new Error('旧请求尚未开始'); };
  const stale = new Promise<Overview>((resolve) => { deliverStale = resolve; });
  const latest = {
    ...available, orders: [delayed[1]],
    kpis: { ...available.kpis, confirmed_delayed_order_count: 1 },
  } satisfies Overview;
  const capture = vi.fn(() => 'blob:test-late-scope');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const api = vi.fn().mockResolvedValueOnce(available);
  if (race) api.mockReturnValueOnce(stale);
  api.mockResolvedValue(latest);

  render(<QueryClientProvider client={makeQueryClient()}>
    {setup(available, '/analysis/overview?sales_order_no=0000', api as Api)}
  </QueryClientProvider>);
  try {
    expect(await screen.findByRole('heading', { name: '订单 0000' })).toBeVisible();
    act(() => focusManager.setFocused(false));
    act(() => focusManager.setFocused(true));
    await waitFor(() => expect(api).toHaveBeenCalledTimes(2));
    if (race) {
      const list = within(screen.getByRole('region', { name: '订单跟进' }));
      await userEvent.setup().click(list.getByRole('button', { name: '导出 CSV' }));
      await waitFor(() => expect(capture).toHaveBeenCalledTimes(1));
    }
    expect(await within(screen.getByRole('group', { name: /^经营风险$/ })).findByRole('button', { name: /^已确认延期单数\s*1\s*单$/ })).toBeVisible();
    await waitFor(() => expect(screen.getByLabelText('概览来向')).not.toHaveTextContent('sales_order_no'));
    if (race) await act(async () => { deliverStale(available); });
    expect(screen.queryByRole('dialog', { name: '经营单据明细' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '0000' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '0001' })).toBeVisible();
  } finally {
    act(() => focusManager.setFocused(undefined));
  }
});
