import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { ApiError, type Api } from '../../../lib/api';
import { BrowserSearchProvider } from '../../../lib/use-optional-search';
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

function setup(data: Overview, path = '/analysis/overview', api: Api = async <T,>() => data as T) {
  return <MemoryRouter initialEntries={[path]}><BrowserSearchProvider><WorkbenchTheme>
    <OverviewPage api={api} token="" workspaceId={1} logout={() => undefined}
      canRead canConfigure={false} />
  </WorkbenchTheme></BrowserSearchProvider></MemoryRouter>;
}

test('KPI 表示服务端值，订单深链精确打开没有跟进标签的记录', async () => {
  render(setup(available, '/analysis/overview?sales_order_no=ON-TIME-0007'));
  expect(await screen.findByRole('button', { name: /已确认逾期总额.*12345\.67.*元/ })).toBeVisible();
  expect(screen.getByRole('button', { name: /合产未分配件数.*17\.50.*件/ })).toBeVisible();
  const dialog = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
  expect(dialog.getByRole('heading', { name: '订单 ON-TIME-0007' })).toBeVisible();
  expect(dialog.queryByRole('link', { name: '查看关联合同原文' })).not.toBeInTheDocument();
});

test('导出前重新读取授权，撤权后不下载旧表格或保留可见订单', async () => {
  const capture = vi.fn();
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: capture, revokeObjectURL: vi.fn() }));
  const api = vi.fn().mockResolvedValueOnce(available).mockRejectedValueOnce(new ApiError(403, '此经营预警权限已收回'));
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
