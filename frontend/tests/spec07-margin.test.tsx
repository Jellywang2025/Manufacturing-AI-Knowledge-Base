import { App } from 'antd';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { MarginPage } from '../src/features/margin';
import type { Row, Result, Policy } from '../src/features/margin/api';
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
  expect(await screen.findByRole('button', { name: urgent.order_no })).toBeInTheDocument();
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
