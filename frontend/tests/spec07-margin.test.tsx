import { App } from 'antd';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { MarginPage } from '../src/features/margin';
import type { Row, Result, Policy } from '../src/features/margin/api';
import { WorkbenchNavigationProvider } from '../src/lib/workbench-navigation';
import type { Api } from '../src/lib/api';
import type { PageContext } from '../src/routes/page';

const workspace = { id: 12, code: 'margin-factory', name: '毛利演示厂' };
const policy: Policy = { version: 1, basis: 'contract', include_expedite: true, redline: '0.10' };
const urgent: Row = {
  order_no: 'PERF-CASH-7', status: 'valid', fact_version: 'fact-one', policy_version: 1, basis: 'contract',
  include_expedite: true, revenue: '300000', cost: '240000', expedite: '48000', freight: '9135.27',
  discount: '6000', margin: '6000', margin_rate: '0.02', reasons: [], proposal_id: null,
  evidence: [{ source: 'margin_cost', field: 'cost', record_id: 'PERF-CASH-7', reference: '本地加班结算依据' }],
};

function context(api: Api, permissions: string[]): PageContext {
  return {
    api, workspace, workspaces: [workspace], allows: (key: string) => permissions.includes(key), wrongWorkspace: false,
    signal: new AbortController().signal, token: 'test-session', logout: vi.fn(), onWorkspaceCreated: vi.fn(),
    attachmentTransfer: {} as PageContext['attachmentTransfer'],
    libraryTransfer: {} as PageContext['libraryTransfer'],
    reportDownload: vi.fn(),
    profile: { workspace_id: 12, user_id: 10, username: 'finance', is_fde_admin: false, role_ids: [1],
      dept_id: 1, data_scope: 'DEPT_ONLY', dept_descendants: [], permissions },
  };
}

function view(ctx: PageContext) {
  return <MemoryRouter><App><MarginPage context={ctx} /></App></MemoryRouter>;
}

async function loadedOrder() {
  // 先等策略和列表依次返回，再核对可操作按钮。避免请求期间反复遍历整页的无障碍树。
  await screen.findByText(urgent.order_no);
  return screen.getByRole('button', { name: urgent.order_no });
}

test('加急费对照同屏展示企业口径，成本抽屉从正式依据重取', async () => {
  const requested = vi.fn(async (path: string) => {
    if (path.endsWith('/policy')) return policy;
    if (path.endsWith('/' + urgent.order_no)) return urgent;
    const compare = path.includes('include_expedite=false');
    const row = compare ? { ...urgent, include_expedite: false, margin: '54000', margin_rate: '0.18' } : urgent;
    const page: Result = { items: [row], total: 1, valid_count: 1, missing_count: 0, limit: 20, offset: 0,
      margin: row.margin, margin_rate: row.margin_rate, policy_version: 1, breakdown: [] };
    return page;
  });
  const user = userEvent.setup();
  render(view(context(requested as Api, ['margin:read', 'margin:write'])));
  expect(await loadedOrder()).toBeInTheDocument();
  await user.click(await screen.findByRole('switch'));
  expect(await screen.findByText('企业口径毛利')).toBeVisible();
  expect(screen.getByText('54,000.00 元 · 18%')).toBeVisible();
  await user.click(screen.getByRole('button', { name: urgent.order_no }));
  const drawer = await screen.findByRole('dialog');
  expect(await within(drawer).findByText('本地加班结算依据')).toBeVisible();
  expect(within(drawer).getByText('不分摊加急费')).toBeVisible();
  expect(within(drawer).getByRole('button', { name: '补录成本' })).toBeVisible();
  expect(within(drawer).getByRole('link', { name: '查看经营原单' })).toHaveAttribute(
    'href', '/analysis/overview?sales_order_no=PERF-CASH-7&workspace=12',
  );
  expect(requested.mock.calls.some(([path]) => /include_expedite=false/.test(path))).toBe(true);
  expect(requested.mock.calls.some(([path]) => path.includes('order_no=PERF-CASH-7')
    && path.includes('policy_version=1') && path.includes('include_expedite=false'))).toBe(true);
});

test('未授毛利权限时不发送读请求', () => {
  const api = vi.fn();
  render(view(context(api as Api, [])));
  expect(screen.getByText('当前账号无权查看订单毛利')).toBeVisible();
  expect(api).not.toHaveBeenCalled();
});


test('对照详情保留企业生效卡的入口', async () => {
  const formal = { ...urgent, proposal_id: 44 };
  const requested = vi.fn(async (path: string) => {
    if (path.endsWith('/policy')) return policy;
    if (path.endsWith('/' + urgent.order_no)) return formal;
    if (path === '/harness/proposals/44') throw new Error('受控卡片查询');
    const row = path.includes('include_expedite=false')
      ? { ...urgent, include_expedite: false, margin: '54000' } : formal;
    return { items: [row], total: 1, valid_count: 1, missing_count: 0, limit: 20, offset: 0,
      policy_version: 1, margin: row.margin, margin_rate: row.margin_rate, breakdown: [] };
  });
  const user = userEvent.setup();
  render(view(context(requested as Api, ['margin:read', 'margin:decide'])));
  await user.click(await screen.findByRole('switch'));
  await user.click(await loadedOrder());
  const drawer = await screen.findByRole('dialog');
  expect(await within(drawer).findByText('企业生效卡 · 签约收入 · 分摊加急费')).toBeVisible();
  expect(within(drawer).getByRole('link', { name: '查看待我拍板' })).toBeVisible();
  expect(requested.mock.calls.some(([path]) => path === '/harness/proposals/44')).toBe(true);
});

function finishMotion(dialog: HTMLElement) {
  fireEvent(dialog, new Event('AnimationEvent' in window ? 'animationend' : 'webkitAnimationEnd', { bubbles: true }));
}

async function discardPrompt() {
  const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
  const dialog = title.closest<HTMLElement>('[role="dialog"]')!;
  await waitFor(() => {
    // 弹窗刚挂载就已拿到焦点。jsdom 不会为仍透明的入场动画发送结束事件。
    if (dialog.matches('.ant-zoom-appear-active, .ant-zoom-enter-active')) finishMotion(dialog);
    expect(title).toBeVisible();
  });
  return dialog;
}

test('成本草稿经页签切换及浏览器返回确认后才离开', async () => {
  const api = vi.fn(async (path: string) => {
    if (path.endsWith('/policy')) return policy;
    if (path.endsWith('/' + urgent.order_no)) return urgent;
    return { items: [urgent], total: 1, valid_count: 1, missing_count: 0, limit: 20, offset: 0,
      policy_version: 1, margin: urgent.margin, margin_rate: urgent.margin_rate, breakdown: [] };
  });
  const router = createMemoryRouter([
    { path: '/outside', element: <App><p>其他页面</p></App> },
    { path: '/business/margin', element: <App><WorkbenchNavigationProvider>
      <MarginPage context={context(api as Api, ['margin:read', 'margin:write'])} />
    </WorkbenchNavigationProvider></App> },
  ], { initialEntries: ['/outside', '/business/margin'] });
  render(<RouterProvider router={router} />);
  fireEvent.click(await loadedOrder());
  const drawer = within(await screen.findByRole('dialog'));
  fireEvent.click(await drawer.findByRole('button', { name: '补录成本' }));
  const region = await screen.findByLabelText('归属区域');
  fireEvent.change(region, { target: { value: '华北' } });
  fireEvent.click(screen.getByRole('tab', { name: '变更历史' }));
  const prompt = await discardPrompt();
  fireEvent.click(within(prompt).getByRole('button', { name: '继续编辑' }));
  expect(region).toHaveValue('华北');
  await waitFor(() => {
    if (prompt.isConnected && prompt.classList.contains('ant-zoom-leave-active')) finishMotion(prompt);
    expect(prompt).not.toBeInTheDocument();
  });
  await act(async () => { await router.navigate(-1); });
  const discard = within(await discardPrompt()).getByRole('button', { name: /舍\s*弃/ });
  expect(discard).toBeVisible();
  fireEvent.click(discard);
  expect(await screen.findByText('其他页面')).toBeVisible();
});
