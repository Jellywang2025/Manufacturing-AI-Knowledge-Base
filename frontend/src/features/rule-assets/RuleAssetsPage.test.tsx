import { focusManager, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { createApi } from '../../lib/api';
import { BrowserSearchProvider } from '../../lib/use-optional-search';
import { makeQueryClient } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { WorkbenchTheme } from '../../theme/WorkbenchTheme';
import { createReportDownload } from '../analytics/reports/api';
import { createAttachmentTransfer } from '../fde-checklist/api';
import { createLibraryTransfer } from '../knowledge/library/api';
import { RuleAssetsPage } from './RuleAssetsPage';
import type { AssetDetail } from './api';

const root = '/api/v1/knowledge/rule-assets';
const rule: AssetDetail = {
  id: 14, title: '华兴回款待确认', summary: '余额达到 15 万元', kind: 'rule', object_type: 'receivable',
  status: 'pending', source: 'factory', version: 3, active_version: null, updated_at: '2026-12-29T14:00:00Z',
  content: {
    groups: [[{ metric: 'amount_due', operator: 'gte', threshold: '150000' }]],
    action: 'trigger', level: 'high',
  },
};

function mount(isFde: boolean, response: (url: URL, method: string, init: RequestInit) => Response, search = '') {
  const transport = vi.fn((path: string, init: RequestInit) =>
    response(new URL(path, 'https://fixture.invalid'), init.method ?? 'GET', init));
  vi.stubGlobal('fetch', transport);
  const workspace = { id: 1, code: 'test', name: '华兴' };
  const signal = new AbortController().signal;
  const logout = vi.fn();
  const context: PageContext = {
    api: createApi(), signal, token: '', workspace, workspaces: [workspace], wrongWorkspace: false,
    logout, onWorkspaceCreated: vi.fn(),
    attachmentTransfer: createAttachmentTransfer('', workspace.id, logout, signal),
    libraryTransfer: createLibraryTransfer('', workspace.id, logout, signal),
    reportDownload: createReportDownload('', workspace.id, logout, signal),
    allows: () => true, profile: {
      user_id: 9, is_fde_admin: isFde, data_scope: 'ALL', permissions: ['rules:read', 'rules:activate'],
      username: '测试账号', workspace_id: workspace.id, role_ids: [1], dept_id: null, dept_descendants: [],
    },
  };
  render(<MemoryRouter initialEntries={['/knowledge/rule-assets' + search]}>
    <BrowserSearchProvider><QueryClientProvider client={makeQueryClient()}>
      <WorkbenchTheme><RuleAssetsPage context={context} /></WorkbenchTheme>
    </QueryClientProvider></BrowserSearchProvider>
  </MemoryRouter>);
  return transport;
}

const page = (items: unknown[], total = items.length) => Response.json({ items, total, limit: 20, offset: 0 });

afterEach(() => focusManager.setFocused(undefined));

test('企业决策者从待激活卡按原版本拍板，收到回执后读回生效版本', async () => {
  const user = userEvent.setup();
  let activated = false;
  const calls = mount(false, (url, method, init) => {
    if (url.pathname === root + '/defaults') return Response.json([]);
    if (url.pathname === root + '/pending') return page(activated ? [] : [{
      ...rule, asset_id: rule.id, created_at: rule.updated_at,
    }]);
    if (url.pathname === root + '/14') {
      return Response.json(activated ? { ...rule, active_version: 3, status: 'active' } : rule);
    }
    if (url.pathname === root + '/14/decisions' && method === 'POST') {
      expect(JSON.parse(String(init.body))).toEqual({ action: 'activate', version: 3 });
      activated = true;
      return Response.json({ asset_id: 14, status: 'active', version: 3 });
    }
    if (url.pathname === root) return page([rule]);
    throw new Error(`意外请求 ${method} ${url.pathname}`);
  });
  await user.click(screen.getByRole('tab', { name: '待激活' }));
  await user.click(await screen.findByRole('button', { name: '查看并决定' }));
  const detail = within(await screen.findByRole('dialog', { name: rule.title }));
  expect(detail.queryByRole('button', { name: '编辑草案' })).not.toBeInTheDocument();
  await user.click(detail.getByRole('button', { name: '激活启用' }));
  expect(await detail.findByText('已启用')).toBeVisible();
  expect(calls.mock.calls.filter(([url]) => url.endsWith('/14/decisions'))).toHaveLength(1);
});

test('FDE 能打开结构化条件编辑器，详情中没有拍板按钮', async () => {
  const user = userEvent.setup();
  mount(true, (url, method) => {
    if (url.pathname === root + '/defaults') return Response.json([]);
    if (url.pathname === root + '/14') return Response.json(rule);
    if (url.pathname === root && method === 'GET') return page([rule]);
    throw new Error(`意外请求 ${method} ${url.pathname}`);
  });
  expect(screen.queryByRole('tab', { name: '待激活' })).not.toBeInTheDocument();
  await user.click(await screen.findByRole('button', { name: rule.title }));
  const detail = within(await screen.findByRole('dialog', { name: rule.title }));
  expect(detail.queryByRole('button', { name: '激活启用' })).not.toBeInTheDocument();
  await user.click(detail.getByRole('button', { name: '关闭' }));
  await user.click(screen.getByRole('button', { name: '新建规则' }));
  const editor = within(await screen.findByRole('dialog', { name: '新建业务规则' }));
  expect(editor.getByText('指标')).toBeVisible();
  expect(editor.getByText('运算符')).toBeVisible();
  await user.click(editor.getByRole('button', { name: '添加条件组' }));
  expect(editor.getByText('条件组 2')).toBeVisible();
  await waitFor(() => expect(editor.getAllByText('阈值')).toHaveLength(2));
});

test.each([
  ['退回微调', '退回微调', 4, 'pending'],
  ['暂不启用', '暂不启用', 4, 'pending'],
  ['停用', '确认停用此资产？', 3, 'active'],
] as const)('窗口复核更新后关闭旧版「%s」确认，阻断未经确认的写入', async (action, confirmation, version, status) => {
  const user = userEvent.setup();
  let current = rule;
  const calls = mount(false, (url, method) => {
    if (url.pathname === root + '/defaults') return Response.json([]);
    if (url.pathname === root + '/14') return Response.json(current);
    if (url.pathname === root) return page([current]);
    if (method === 'POST') return Response.json({}, { status: 409 });
    throw new Error(`意外请求 ${method} ${url.pathname}`);
  });
  await user.click(await screen.findByRole('button', { name: rule.title }));
  const old = within(await screen.findByRole('dialog', { name: rule.title }));
  await user.click(old.getByRole('button', { name: action }));
  if (action === '停用') {
    expect(await screen.findByText(confirmation)).toBeVisible();
  } else {
    const dialog = within(await screen.findByRole('dialog', { name: confirmation }));
    await user.type(dialog.getByLabelText('处置意见'), '根据我刚核过的版本');
  }
  current = { ...rule, version, status, title: '重新核对后的规则' };
  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });
  expect(await screen.findByRole('dialog', { name: current.title })).toBeVisible();
  await waitFor(() => {
    expect(screen.queryByRole('dialog', { name: confirmation })).not.toBeInTheDocument();
    expect(screen.queryByText('确认停用此资产？')).not.toBeInTheDocument();
  });
  expect(await screen.findByText('资产版本或状态已变化，请重新核对')).toBeVisible();
  expect(calls.mock.calls.filter(([, init]) => init.method === 'POST')).toHaveLength(0);
});

test('操作历史按操作人缩小范围，并打开完整意见和归档快照', async () => {
  const user = userEvent.setup();
  const event = {
    id: 53, version: 2, title: '档案中的规则', status: 'returned', action: 'return', actor_id: 38,
    reason: '请补充完整收款凭证及各分段原单核对结果', created_at: rule.updated_at,
  };
  const calls = mount(false, (url, method) => {
    if (url.pathname === root + '/defaults') return Response.json([]);
    if (url.pathname === root + '/14') return Response.json(rule);
    if (url.pathname === root + '/14/events') return page([event]);
    if (url.pathname === root + '/14/events/53') return Response.json({ ...event, snapshot: {
      id: 39, version: 2, title: '归档前快照', summary: '当时版本的完整摘要', content: rule.content,
      actor_id: 38, created_at: rule.updated_at,
    } });
    if (url.pathname === root) return page([rule]);
    throw new Error(`意外请求 ${method} ${url.pathname}`);
  });
  await user.click(await screen.findByRole('button', { name: rule.title }));
  const detail = within(await screen.findByRole('dialog', { name: rule.title }));
  await user.click(detail.getByRole('tab', { name: '操作历史' }));
  const history = within(detail.getByRole('tabpanel', { name: '操作历史' }));
  await user.type(history.getByRole('textbox', { name: '操作人编号' }), '38');
  await waitFor(() => expect(calls.mock.calls.some(([path]) => path.includes('/14/events?')
    && new URL(path, 'https://fixture.invalid').searchParams.get('actor_id') === '38')).toBe(true));
  await user.click(await history.findByRole('button', { name: '退回微调' }));
  const record = within(await screen.findByRole('dialog', { name: '操作记录详情' }));
  expect(await record.findByText(event.reason)).toBeVisible();
  expect(record.getByText('归档前快照')).toBeVisible();
});

test('深链和页签切换保留当前工作空间的分页与筛选', async () => {
  const user = userEvent.setup();
  const query = '?rules.1.assets-rule.page=2&rules.1.assets-rule.q=华兴'
    + '&rules.1.assets-rule.status=pending&rules.1.assets-rule.from=2026-12-29&rules.1.assets-rule.to=2026-12-30'
    + '&rules.2.assets-rule.q=其他空间';
  const calls = mount(false, (url, method) => {
    if (url.pathname === root + '/defaults') return Response.json([]);
    if (url.pathname === root) return page(url.searchParams.get('kind') === 'guide' ? [] : [rule], 21);
    throw new Error(`意外请求 ${method} ${url.pathname}`);
  }, query);
  const ruleRequests = () => calls.mock.calls.map(([path]) => new URL(path, 'https://fixture.invalid'))
    .filter((url) => url.pathname === root && url.searchParams.get('kind') === 'rule');
  expect(await screen.findByRole('button', { name: rule.title })).toBeVisible();
  expect(ruleRequests()[0].searchParams.get('offset')).toBe('20');
  await user.click(screen.getByRole('tab', { name: '场景指导书' }));
  await user.click(screen.getByRole('tab', { name: '业务规则' }));
  await waitFor(() => expect(ruleRequests()).toHaveLength(2));
  expect(Object.fromEntries(ruleRequests()[1].searchParams)).toMatchObject({
    offset: '20', q: '华兴', status: 'pending',
    from: '2026-12-29T00:00:00+08:00', to: '2026-12-30T23:59:59.999999+08:00',
  });
});

test('重置本单特批筛选清除对象并恢复两类台账记录', async () => {
  const user = userEvent.setup();
  const entries = [
    { id: 21, risk: 'receivable', object_id: 'HX-回款原单' },
    { id: 22, risk: 'commitment', object_id: 'HX-交付承诺' },
  ].map((entry) => ({ ...entry, status: 'active', expires_on: '2026-12-31', created_at: rule.updated_at }));
  const risks: (string | null)[] = [];
  mount(false, (url) => {
    if (url.pathname !== root + '/exceptions') return page([]);
    const risk = url.searchParams.get('risk');
    risks.push(risk);
    return page(entries.filter((entry) => risk === null || entry.risk === risk));
  }, '?ruleTab=exceptions');
  const delivery = 'HX-交付承诺';
  expect(await screen.findByRole('button', { name: delivery })).toBeVisible();
  await user.click(screen.getByRole('combobox', { name: '筛选特批对象' }));
  await user.click(await screen.findByText('回款原单', { selector: '.ant-select-item-option-content' }));
  await waitFor(() => expect(risks.at(-1)).toBe('receivable'));
  expect(await screen.findByRole('button', { name: 'HX-回款原单' })).toBeVisible();
  expect(screen.queryByRole('button', { name: delivery })).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '重置筛选' }));
  expect(await screen.findByRole('button', { name: delivery })).toBeVisible();
  expect(screen.getByText('全部对象')).toBeVisible();
  expect(risks.at(-1)).toBeNull();
});
