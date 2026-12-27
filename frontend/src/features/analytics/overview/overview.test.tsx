import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../../../app/App';
import type { AnalysisRun } from '../playbook/api';

// 在本文件的交互开始前完成真实分析结果模块的首次转换。
await import('../playbook/AnalysisResultView');

const page = '/analysis/overview';
// 拟定 HTTP 路径、字段、权限编码和枚举值。交互通过真实 App，网络替身只提供回执。
const api = `/api/v1${page}`;
const canRead = 'analytics:overview:read';
const canSupplement = 'analytics:settlement:supplement';
const accounts = {
  sales: { user_id: 11, username: '销售经办人', is_fde_admin: false, permissions: [canRead] },
  finance: { user_id: 12, username: '财务负责人', is_fde_admin: false, permissions: [canRead, canSupplement] },
  admin: { user_id: 13, username: '工作空间管理员', is_fde_admin: true, permissions: [canRead, canSupplement] },
};
type Account = keyof typeof accounts;
type Priority = 'order_first' | 'receivables_first';

const delivery = [
  { sales_order_no: '0007', promised_date: '2026-05-11', unshipped_quantity: 30,
    labels: ['已确认延期', '发收有差异'],
    shipments: [{ shipment_no: 'SH-101', shipped_quantity: 30, signed_quantity: 25, difference_quantity: 5 }],
    reference_letters: [{ reference_no: 'LF-01', label: '未生效参考函件', proposed_date: '2026-06-03' }] },
  { sales_order_no: '0012', promised_date: '2026-05-19', unshipped_quantity: 5,
    labels: ['临期未发齐', '发收有差异'],
    shipments: [{ shipment_no: 'SH-102', shipped_quantity: 45, signed_quantity: 40, difference_quantity: 5 }] },
  { sales_order_no: '0019', promised_date: '2026-05-11', unshipped_quantity: 0,
    labels: ['缺签收凭据'],
    shipments: [{ shipment_no: 'SH-103', shipped_quantity: 55, signed_quantity: null, difference_quantity: null }] },
];
const workOrders = [{ work_order_no: 'WO-01', completed_quantity: 100, unallocated_quantity: 10,
  unallocated_label: '分配待定', allocations: [
    { sales_order_no: '0007', allocated_quantity: 60 }, { sales_order_no: '0012', allocated_quantity: 30 },
  ] }];

function installServer() {
  const priorities = new Map<Account, Priority>();
  const saves: Array<{ account: Account; body: Record<string, unknown> }> = [];
  let warningDays = 7;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const headers = new Headers(init?.headers);
    const token = headers.get('Authorization')?.replace('Bearer overview-', '');
    if (token !== 'sales' && token !== 'finance' && token !== 'admin') {
      return Response.json({ detail: '无效会话' }, { status: 401 });
    }
    if (url === '/api/v1/auth/me') {
      return Response.json({ ...accounts[token], workspace_id: 9, data_scope: 'ALL' });
    }
    if (url === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'pump', name: '泵业工厂' }]);
    if (url === '/api/v1/system/settings/model' && method === 'GET' && token === 'admin') {
      return Response.json({ source: 'default', base_url: 'https://model.invalid/v1', model_name: '测试模型' });
    }
    if (url.startsWith(api)) expect(headers.get('X-Workspace-Id')).toBe('9');
    if (url === api && method === 'GET') {
      const saved = saves.at(-1);
      return Response.json({ priority: priorities.get(token) ?? 'order_first', warning_days: warningDays,
        mapping_version_id: 3, ruling_version_id: 4, orders: delivery, work_orders: workOrders,
        receivables: [
          { id: 'record-77', contract_no: 'HT-77', status: saved ? '已确认逾期' : '资料不足·待补依据',
            due_date: saved?.body.due_date ?? null, outstanding_amount: '700', paid_amount: '300',
            prepayment_status: '已结清', missing_items: saved ? [] : ['payment_term'],
            can_supplement: token !== 'sales', source: saved ? { label: '人工补录说明', user_id: 12,
              username: '财务负责人', created_at: '2026-05-14T08:00:00+08:00' } : null },
          { id: 'record-88', contract_no: 'HT-88', status: '资料不足·待补依据', due_date: null,
            outstanding_amount: null, missing_items: ['payment_term', 'amount_conflict'],
            can_supplement: token !== 'sales', source: null },
        ] });
    }
    if (url === `${api}/preference` && method === 'PUT') {
      priorities.set(token, JSON.parse(String(init?.body)).priority);
      return new Response(null, { status: 204 });
    }
    if (url === `${api}/settings` && method === 'PUT' && token === 'admin') {
      warningDays = JSON.parse(String(init?.body)).warning_days;
      return new Response(null, { status: 204 });
    }
    if (url === `${api}/receivables/record-77/supplement` && method === 'PUT') {
      if (token === 'sales') return Response.json({ detail: '缺少补充结算依据权限' }, { status: 403 });
      saves.push({ account: token, body: JSON.parse(String(init?.body)) });
      return new Response(null, { status: 204 });
    }
    return Response.json({ detail: '接口不存在' }, { status: 404 });
  });
  vi.stubGlobal('fetch', fetch);
  return { fetch, saves };
}

async function openApp(account: Account, path = page) {
  sessionStorage.setItem('makb.session', `overview-${account}`);
  const app = render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
  await screen.findByRole('heading', { name: '经营预警概览' });
  expect(screen.getByRole('link', { name: '经营预警概览' })).toHaveAttribute('href', page);
  return app;
}

async function expectFirst(name: 'orders' | 'receivables') {
  const main = within(screen.getByRole('main'));
  const order = await main.findByRole('heading', { name: /订单(履约)?跟进/ });
  const payment = await main.findByRole('heading', { name: /回款催收/ });
  const [first, second] = name === 'orders' ? [order, payment] : [payment, order];
  expect(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
}

test('AC-01 两个账号从工作台切换置顶视角并在重新进入后独立保持', async () => {
  const server = installServer();
  async function pin(option: RegExp, first: 'orders' | 'receivables', account: Account) {
    const control = screen.getByRole('button', { name: option });
    expect(control).toBeVisible();
    expect(control).toBeEnabled();
    fireEvent.click(control);
    const preference = first === 'orders' ? 'order_first' : 'receivables_first';
    await waitFor(() => expect(server.fetch.mock.calls.some(([path, request]) => path === `${api}/preference`
      && request?.method === 'PUT' && new Headers(request.headers).get('Authorization') === `Bearer overview-${account}`
      && JSON.parse(String(request.body)).priority === preference)).toBe(true));
    await expectFirst(first);
  }
  const sales = await openApp('sales', '/');
  await expectFirst('orders');
  await pin(/回款催收优先/, 'receivables', 'sales');
  sales.unmount();
  const reopenedSales = await openApp('sales');
  await expectFirst('receivables');
  reopenedSales.unmount();

  const finance = await openApp('finance');
  await expectFirst('orders');
  await pin(/回款催收优先/, 'receivables', 'finance');
  await pin(/订单跟进优先/, 'orders', 'finance');
  finance.unmount();
  await openApp('sales');
  await expectFirst('receivables');
});

test('AC-01 从订单单号核对未生效征询函、发收差额和缺签收提示', async () => {
  installServer();
  const user = userEvent.setup();
  const app = await openApp('sales');
  const main = within(screen.getByRole('main'));
  await user.click(await main.findByText('0007', { exact: true }));
  const details = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
  expect(await details.findByText('SH-101', { exact: true })).toBeVisible();
  expect(details.getByText(/未生效参考函件/)).toBeVisible();
  expect(details.getByText(/2026[-/]0?5[-/]11/)).toBeVisible();
  expect(main.queryAllByText(/已确认延期/).length).toBeGreaterThan(0);
  expect(main.queryAllByText(/发收有差异/).length).toBeGreaterThan(0);
  app.unmount();

  await openApp('sales');
  const reopened = within(screen.getByRole('main'));
  await user.click(await reopened.findByText('0019', { exact: true }));
  const nextDetails = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
  expect(await nextDetails.findByText('SH-103', { exact: true })).toBeVisible();
  expect(nextDetails.getByText(/不判延期/)).toBeVisible();
});

test('AC-01 管理员可从预警设置选择 15 天并保存', async () => {
  const server = installServer();
  const user = userEvent.setup();
  await openApp('admin');
  const localSettings = within(screen.getByRole('main')).queryByRole('button', { name: /预警设置|设置预警/ });
  if (localSettings) await user.click(localSettings);
  else await user.click(screen.getByRole('link', { name: '系统设置' }));
  const quickChoice = await screen.findByText(/^15\s*天$/);
  await user.click(quickChoice);
  const form = quickChoice.closest('form');
  const save = form ? within(form).queryByRole('button', { name: /保存/ })
    : screen.queryByRole('button', { name: /保存.*预警/ });
  if (save) await user.click(save);
  await waitFor(() => expect(server.fetch.mock.calls.some(([path, options]) =>
    String(path) === `${api}/settings` && options?.method === 'PUT'
      && JSON.parse(String(options.body)).warning_days === 15,
  )).toBe(true));
});

test('AC-02 销售可看缺项但不能补录，财务无附件保存后看到分类及来源', async () => {
  const server = installServer();
  const user = userEvent.setup();
  const sales = await openApp('sales');
  await user.click(await screen.findByText('HT-88', { exact: true }));
  expect(await screen.findByText(/金额冲突/)).toBeVisible();
  expect(screen.getByText(/缺.*账期|缺.*付款节点|付款节点缺失/)).toBeVisible();
  const hidden = screen.queryByRole('button', { name: '在线补录依据' });
  if (hidden) expect(hidden).toBeDisabled();
  sales.unmount();

  await openApp('finance');
  await user.click(await screen.findByText('HT-77', { exact: true }));
  await user.click(await screen.findByRole('button', { name: '在线补录依据' }));
  const dialog = within(await screen.findByRole('dialog', { name: '补充结算依据' }));
  const due = dialog.getByLabelText(/到期日/);
  await user.type(due, '2026-05-13');
  await user.type(dialog.getByLabelText(/情况说明/), '与财务核对，余款按约定到期。');
  await user.click(dialog.getByRole('button', { name: /保存/ }));
  expect(await screen.findByText('已确认逾期', { exact: true })).toBeVisible();
  expect(await screen.findByText(/人工补录说明/)).toBeVisible();
  expect(screen.getAllByText(/财务负责人/).length).toBeGreaterThan(1);
  expect(screen.getByText(/2026[-/.年]0?5[-/.月]14/)).toBeVisible();
  expect(server.saves).toHaveLength(1);
  expect(server.saves[0]).toMatchObject({ account: 'finance', body: {
    due_date: '2026-05-13', explanation: '与财务核对，余款按约定到期。',
  } });
  expect(server.saves[0].body.attachment_ids ?? []).toEqual([]);
});

test('FDE 刷新非默认空间的单号归因链接仍命中原企业，撤权后拒绝回落', async () => {
  const primary = { id: 1, code: 'first', name: '甲企业' };
  const linked = { id: 2, code: 'second', name: '乙企业' };
  const requests: string[] = [];
  let workspaces = [primary, linked];
  const chart = { title: '趋势', unit: '件', series: [], categories: [] };
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const scope = new Headers(init?.headers).get('X-Workspace-Id') ?? '';
    if (path === '/api/v1/auth/me') return Response.json({ ...accounts.admin, workspace_id: null, data_scope: 'ALL' });
    if (path === '/api/v1/workspaces') return Response.json(workspaces);
    if (path === api) return Response.json({ priority: 'order_first', warning_days: 7, mapping_version_id: 3,
      orders: delivery.map((row) => ({ ...row, shipments: row.shipments.map((shipment) => ({
        ...shipment, shipment_no: `${scope}-${shipment.shipment_no}`,
      })) })), receivables: [], work_orders: [] });
    if (path === '/api/v1/analysis/otc/runs') {
      requests.push(scope);
      return Response.json({ analysis_id: 1, scene: 'fulfillment', business_date: '2026-12-10',
        generated_at: '2026-12-10T00:00:00Z', data_updated_at: null, mapping_version_id: 3,
        ruling_version_id: 4, ruling_method: null, evidence_notice: null, batch_ids: [], source_systems: [],
        metrics: {}, metric_definitions: {}, rows: [{ number: '0007', category: '销售订单',
          facts: { '待发量': scope === String(linked.id) ? '701' : '107' } }],
        checks: [], chart, trend: chart, warnings: [], limitations: [], narrative: '履约', evidence: [],
      } satisfies AnalysisRun);
    }
    return Response.json({ detail: '接口不存在' }, { status: 404 });
  }));
  const user = userEvent.setup();
  try {
    const overview = await openApp('admin', '/analysis/overview?workspace=2&sales_order_no=0007');
    const detail = within(await screen.findByRole('dialog', { name: '经营单据明细' }));
    const href = detail.getByRole('link', { name: '进入场景归因' }).getAttribute('href')!;
    expect(new URL(href, 'http://localhost').searchParams.get('workspace')).toBe('2');
    overview.unmount();
    const refreshed = render(<MemoryRouter initialEntries={[href]}><App /></MemoryRouter>);
    await user.click(await screen.findByRole('button', { name: '运行分析' }));
    await waitFor(() => expect(requests).toEqual(['2']));
    expect(within(await screen.findByRole('region', { name: '所选订单 0007' })).getByText('701')).toBeVisible();
    refreshed.unmount();

    const old = render(<MemoryRouter initialEntries={['/analysis/otc?sales_order_no=0007']}><App /></MemoryRouter>);
    expect(await screen.findByText('链接缺少企业工作空间，请从经营单据重新进入。')).toBeVisible();
    expect(screen.queryByRole('button', { name: '运行分析' })).not.toBeInTheDocument();
    old.unmount();

    workspaces = [primary];
    render(<MemoryRouter initialEntries={[href]}><App /></MemoryRouter>);
    expect(await screen.findByText('无法访问链接指定的企业工作空间')).toBeVisible();
    expect(screen.queryByRole('button', { name: '运行分析' })).not.toBeInTheDocument();
    expect(requests).toEqual(['2']);
  } finally {
    vi.unstubAllGlobals();
  }
});
