import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../lib/api';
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

function mount(isFde: boolean, response: (url: URL, method: string, init: RequestInit) => Response) {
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
  render(<WorkbenchTheme><RuleAssetsPage context={context} /></WorkbenchTheme>);
  return transport;
}

const page = (items: unknown[], total = items.length) => Response.json({ items, total, limit: 20, offset: 0 });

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
  await user.click(detail.getByRole('button', { name: 'Close' }));
  await user.click(screen.getByRole('button', { name: '新建规则' }));
  const editor = within(await screen.findByRole('dialog', { name: '新建业务规则' }));
  expect(editor.getByText('指标')).toBeVisible();
  expect(editor.getByText('运算符')).toBeVisible();
  await user.click(editor.getByRole('button', { name: '添加条件组' }));
  expect(editor.getByText('条件组 2')).toBeVisible();
  await waitFor(() => expect(editor.getAllByText('阈值')).toHaveLength(2));
});
