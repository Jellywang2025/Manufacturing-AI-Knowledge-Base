import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

test('追溯总览以精确合同记录打开详情，责任人按来源批次落仓人解释', async () => {
  const requests = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '历史核对员', is_fde_admin: false,
      data_scope: 'ALL', permissions: ['ontology:mapping:read'],
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('9');
    if (url.pathname === '/api/v1/workspaces/9/history') {
      expect(url.searchParams.get('category')).toBe('business');
      expect(url.searchParams.get('kind')).toBe('contract');
      return Response.json({ total: 1, offset: 0, limit: 20, items: [{
        category: 'business', kind: 'contract', id: 'record+exact', parent_id: 811,
        title: '合同 0008', status: 'registered', created_at: '2026-12-01T00:00:00Z', actor_id: 17,
        detail_url: '/api/v1/knowledge/contracts?record_id=record%2Bexact',
      }] });
    }
    if (url.pathname === '/api/v1/knowledge/contracts') {
      expect(url.searchParams.get('record_id')).toBe('record+exact');
      return Response.json([{ id: 'record+exact', contract_no: '合同 0008', customer_name: '华东机件' }]);
    }
    return Response.json({ detail: '资源不存在' }, { status: 404 });
  });
  vi.stubGlobal('fetch', requests);
  sessionStorage.setItem('makb.session', 'family-history-session');
  render(<MemoryRouter initialEntries={['/history?history.category=business&history.kind=contract']}><App /></MemoryRouter>);
  expect(await screen.findByRole('heading', { name: '变更与追溯总览' })).toBeVisible();
  expect(screen.getByLabelText('来源批次落仓人编号')).toBeVisible();
  expect(screen.queryByRole('button', { name: '合规审计' })).not.toBeInTheDocument();
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: '查看 合同 0008' }));
  expect(await screen.findByText('华东机件')).toBeVisible();
});

test('仅有窄域本体权限时直达历史不发映射和合同请求', async () => {
  const requests = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '部门核对员', is_fde_admin: false,
      data_scope: 'SELF_ONLY', permissions: ['ontology:mapping:read'],
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    return Response.json({ detail: '资源不存在' }, { status: 404 });
  });
  vi.stubGlobal('fetch', requests);
  sessionStorage.setItem('makb.session', 'narrow-history-session');
  render(<MemoryRouter initialEntries={['/history?history.category=business&history.kind=contract']}><App /></MemoryRouter>);
  expect(await screen.findByText('403', { exact: true })).toBeVisible();
  expect(requests.mock.calls.some(([url]) => /\/(?:history|mappings|contracts)(?:[/?]|$)/.test(String(url)))).toBe(false);
});


test('审计字段前后值与中文动作来自实际详情契约，CSV 沿用筛选条件', async () => {
  const calls = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '审计员', is_fde_admin: false,
      data_scope: 'ALL', permissions: ['system:audit:read'],
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('9');
    const row = { id: 82, user_id: 17, actor_name: '张会计', action: 'role.update', action_label: '编辑角色',
      created_at: '2026-12-01T00:00:00Z', ip: '192.0.2.5', request_id: 'synthetic-audit',
      resource_id: 25, diff: { before: { name: '仓储查阅' }, after: { name: '财务查阅' } } };
    if (url.pathname === '/api/v1/system/audit-logs') {
      expect(url.searchParams.get('user_id')).toBe('17');
      expect(url.searchParams.get('action')).toBe('role.update');
      return Response.json([row], { headers: { 'X-Total-Count': '1' } });
    }
    if (url.pathname === '/api/v1/system/audit-logs/82') return Response.json(row);
    if (url.pathname === '/api/v1/system/audit-logs/export') {
      expect(url.searchParams.get('user_id')).toBe('17');
      expect(url.searchParams.get('action')).toBe('role.update');
      expect(url.searchParams.has('limit')).toBe(false);
      return new Response('id,action\r\n82,role.update', { headers: { 'Content-Type': 'text/csv' } });
    }
    return Response.json({ detail: '资源不存在' }, { status: 404 });
  });
  const blob = vi.fn<(csv: Blob) => string>().mockReturnValue('blob:synthetic-audit-file');
  vi.stubGlobal('fetch', calls);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = blob;
    static revokeObjectURL() {}
  });
  const clickDownload = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  try {
    sessionStorage.setItem('makb.session', 'audit-history-session');
    render(<MemoryRouter initialEntries={['/history?history.category=audit&history.actor=17&history.status=role.update']}><App /></MemoryRouter>);
    const user = userEvent.setup();
    expect(await screen.findByText('编辑角色')).toBeVisible();
    expect(screen.getByText('192.0.2.5')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '查看审计 82' }));
    expect(await screen.findByRole('heading', { name: '变更对比' })).toBeVisible();
    await waitFor(() => {
      const diff = screen.getByRole('region', { name: '变更对比' });
      expect(diff).toBeVisible();
      expect(diff).toHaveTextContent('仓储查阅');
      expect(diff).toHaveTextContent('财务查阅');
    });
    const drawer = screen.getByRole('dialog', { name: '审计日志详情' });
    await user.click(within(drawer).getByRole('button', { name: '关闭' }));
    await user.click(screen.getByRole('button', { name: '导出 CSV' }));
    await waitFor(() => expect(blob).toHaveBeenCalledTimes(1));
    expect(await blob.mock.calls[0][0].text()).toContain('82,role.update');
    expect(clickDownload).toHaveBeenCalledTimes(1);
  } finally {
    clickDownload.mockRestore();
  }
});

test('映射历史比较两份 YAML 并将旧版载入编辑草稿，没有发布请求', async () => {
  const oldDraft = { enabled_paths: ['direct'], bindings: [], joins: [] };
  const currentDraft = { enabled_paths: ['framework'], bindings: [], joins: [] };
  const calls = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '映射经办人', is_fde_admin: false,
      data_scope: 'ALL', permissions: ['ontology:mapping:read', 'ontology:mapping:activate'],
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    const mapping = '/api/v1/ontology/mappings';
    const versions = [
      { id: 8, created_by: 17, created_at: '2026-12-02T00:00:00Z', yaml: 'target: 当前发货台账', draft: currentDraft },
      { id: 7, created_by: 17, created_at: '2026-12-01T00:00:00Z', yaml: 'target: 历史发货台账', draft: oldDraft },
    ];
    if (url.pathname === mapping + '/versions' && options?.method !== 'POST') return Response.json(versions);
    if (url.pathname === mapping + '/versions/7') return Response.json(versions[1]);
    if (url.pathname === mapping + '/versions/8') return Response.json(versions[0]);
    if (url.pathname === mapping + '/templates') return Response.json({ objects: [], paths: [], joins: [] });
    if (url.pathname === mapping + '/sources') return Response.json([]);
    if (url.pathname === mapping + '/validate') return Response.json({
      valid: true, coverage: { mapped: 0, required: 0 }, issues: [], allocation_count: 0,
      allocation_page: 1, allocation_page_size: 20,
    });
    if (url.pathname === '/api/v1/workspaces/9/history') return Response.json({
      items: versions.map((version) => ({ category: 'mappings', kind: 'mapping_version', id: version.id,
        title: '对象映射版本', created_at: version.created_at, actor_id: 17, status: 'published', parent_id: null })),
      total: 2, offset: 0, limit: 20,
    });
    return Response.json({ detail: '资源不存在' }, { status: 404 });
  });
  vi.stubGlobal('fetch', calls);
  sessionStorage.setItem('makb.session', 'mapping-history-session');
  render(<MemoryRouter initialEntries={['/history?history.category=mappings&history.before=7&history.after=8&history.compare=1']}><App /></MemoryRouter>);
  expect(await screen.findByRole('heading', { name: '变更对比' })).toBeVisible();
  await waitFor(() => {
    const diff = screen.getByRole('region', { name: '变更对比' });
    expect(diff).toBeVisible();
    expect(diff).toHaveTextContent('历史发货台账');
    expect(diff).toHaveTextContent('当前发货台账');
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole('link', { name: '恢复版本 7 为草稿' }));
  await user.click(await screen.findByRole('button', { name: '恢复为草稿' }));
  expect(await screen.findByText('有未保存的改动')).toBeVisible();
  await waitFor(() => expect(calls.mock.calls.some(([url, options]) =>
    String(url) === '/api/v1/ontology/mappings/validate'
    && JSON.parse(String(options?.body)).enabled_paths?.[0] === 'direct')).toBe(true));
  expect(calls.mock.calls.some(([url, options]) =>
    String(url) === '/api/v1/ontology/mappings/versions' && options?.method === 'POST')).toBe(false);
});
