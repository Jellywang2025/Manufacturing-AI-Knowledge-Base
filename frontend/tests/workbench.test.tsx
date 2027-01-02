import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

function json(value: object, status = 200) {
  return Response.json(value, { status });
}

function mount(path = '/') {
  render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
  return userEvent.setup();
}

function setupSession(admin: boolean, handle?: (path: string, request?: RequestInit) => Response, roleNames: string[] = [],
  workspaces = [{ id: 1, code: 'factory-a', name: '精工制造' }]) {
  const fetch = vi.fn(async (path: string, request?: RequestInit) => {
    if (path === '/api/v1/auth/me') return json({
      workspace_id: admin ? null : 1, user_id: 17, username: admin ? 'fde_admin' : 'operator',
      is_fde_admin: admin, permissions: [], role_ids: roleNames.map((_, index) => index + 1), role_names: roleNames,
      dept_id: null, dept_descendants: [],
    });
    if (path === '/api/v1/workspaces' && request?.method === 'GET') return json(workspaces);
    if (!handle) throw new Error(`Unexpected request: ${path}`);
    return handle(path, request);
  });
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

test.each([2, 3])('迁厂深链只读取当前可访问的目标工厂 %i', async (workspace) => {
  const history: Array<string | null> = [];
  setupSession(true, (path, options) => {
    if (path.startsWith('/api/v1/transfer-pack/history')) {
      history.push(new Headers(options?.headers).get('X-Workspace-Id'));
    }
    return json({ items: [], limit: 20, offset: 0, total: 0 });
  }, [], [{ id: 1, code: 'a', name: '来源工厂' }, { id: 2, code: 'b', name: '目标工厂' }]);
  sessionStorage.setItem('makb.session', 'admin-session');
  mount('/system/settings?settings.tab=transfer&workspace=' + workspace);
  if (workspace === 3) {
    expect(await screen.findByText(/无法访问链接指定的企业工作空间/)).toBeVisible();
    expect(screen.queryByText('导入到当前工厂')).not.toBeInTheDocument();
    expect(history).toEqual([]);
  } else {
    expect(await screen.findByText('导入到当前工厂')).toBeVisible();
    await waitFor(() => expect(history).toContain('2'));
    expect(new Set(history)).toEqual(new Set(['2']));
  }
});

test('首次登录必须改密，改密成功并重新登录后才显示 FDE 工作台', async () => {
  await import('../src/features/system/Organization');
  let changed = false;
  const fetch = setupSession(true, (path, request) => {
    if (path.endsWith('/auth/login')) return json({ access_token: changed ? 'current-token' : 'initial-token', must_change_password: !changed });
    if (path.endsWith('/auth/change-password')) {
      expect(new Headers(request?.headers).get('Authorization')).toBe('Bearer initial-token');
      expect(request?.body).toBe(JSON.stringify({ old_password: 'initial123', new_password: 'updated123' }));
      changed = true;
      return new Response(null, { status: 204 });
    }
    if (path === '/api/v1/auth/logout' && request?.method === 'POST') {
      const headers = new Headers(request.headers);
      expect(headers.get('Authorization')).toBe('Bearer current-token');
      expect(headers.get('X-Workspace-Id')).toBe('1');
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected request: ${path}`);
  });
  const user = mount();
  await user.type(screen.getByLabelText('用户名'), 'fde_admin');
  await user.type(screen.getByLabelText('密码'), 'initial123');
  await user.click(screen.getByRole('button', { name: '登录' }));
  const dialog = await screen.findByRole('dialog', { name: '修改初始密码' });
  expect(screen.queryByRole('navigation', { name: '工作台导航' })).not.toBeInTheDocument();
  expect(fetch.mock.calls.some(([path]) => path.endsWith('/auth/me'))).toBe(false);
  await user.type(within(dialog).getByLabelText('初始密码'), 'initial123');
  await user.type(within(dialog).getByLabelText(/^新密码/), 'updated123');
  await user.type(within(dialog).getByLabelText('确认新密码'), 'updated123');
  await user.click(within(dialog).getByRole('button', { name: '保存密码' }));
  expect(await screen.findByText('密码已更新，请使用新密码登录')).toBeVisible();
  await user.type(screen.getByLabelText('用户名'), 'fde_admin');
  await user.type(screen.getByLabelText('密码'), 'updated123');
  await user.click(screen.getByRole('button', { name: '登录' }));
  await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces',
    expect.objectContaining({ method: 'GET', headers: expect.any(Headers) })));
  expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
  const navigation = screen.getByRole('navigation', { name: '工作台导航' });
  for (const label of ['业务中心', '知识中心', '数据中心', '开放与权限', 'FDE 入企治理']) {
    expect(within(navigation).getByText(label)).toBeVisible();
  }
  expect(within(navigation).getByText('FDE 入企治理')).toBeVisible();
  expect(screen.getByText('FDE 实施视角 · 仅超管可见')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '个人中心' }));
  await user.click(screen.getByRole('menuitem', { name: '退出登录' }));
  expect(await screen.findByRole('heading', { name: '登录工作台' })).toBeVisible();
  expect(fetch.mock.calls.filter(([path]) => path === '/api/v1/auth/logout')).toHaveLength(1);
});

test('企业角色直接打开 FDE 地址也只渲染四组企业导航', async () => {
  setupSession(false, undefined, ['车间主管', '库存经办人']);
  sessionStorage.setItem('makb.session', 'employee-session');
  mount('/fde/checklists');
  expect(await screen.findByText('403', { exact: true })).toBeVisible();
  const header = within(screen.getByRole('group', { name: '全局操作' }));
  expect(header.getByText('operator')).toBeVisible();
  expect(header.getByText('车间主管、库存经办人')).toBeVisible();
  expect(screen.queryByText('FDE 入企治理')).not.toBeInTheDocument();
  expect(screen.queryByText('内部过程档案')).not.toBeInTheDocument();
  expect(screen.queryByText('FDE 实施视角 · 仅超管可见')).not.toBeInTheDocument();
});

test('未分配角色的企业账号在顶栏显示企业成员', async () => {
  setupSession(false);
  sessionStorage.setItem('makb.session', 'employee-session');
  mount();
  const header = within(await screen.findByRole('group', { name: '全局操作' }));
  expect(header.getByText('企业成员')).toBeVisible();
});

test.each([
  { permissions: ['knowledge:read'], heading: '企业资料库', denied: false },
  { permissions: ['ontology:mapping:read'], heading: '对象与表映射', denied: true },
  { permissions: [], heading: '', denied: true },
])('固定首页按页面准入选择，权限 $permissions', async ({ permissions, heading, denied }) => {
  const fetcher = vi.fn(async (path: string) => {
    if (path === '/api/v1/auth/me') return json({
      workspace_id: 1, user_id: 17, username: 'operator', is_fde_admin: false, permissions,
      role_ids: [], dept_id: null, dept_descendants: [], data_scope: 'SELF_ONLY',
    });
    if (path === '/api/v1/workspaces') return json([{ id: 1, code: 'factory-a', name: '精工制造' }]);
    return json([]);
  });
  vi.stubGlobal('fetch', fetcher);
  sessionStorage.setItem('makb.session', 'employee-session');
  mount();
  if (denied) {
    expect(await screen.findByText('当前账号没有可进入的工作台页面')).toBeVisible();
    expect(screen.queryByRole('tab')).not.toBeInTheDocument();
    if (heading) expect(screen.getByRole('link', { name: heading })).toBeVisible();
    expect(fetcher.mock.calls.some(([path]) => path.includes('/ontology/mappings'))).toBe(false);
  } else {
    expect(await screen.findByRole('tab', { name: heading })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: heading })).toBeVisible();
    expect(screen.getByRole('link', { name: '统一智能对话助手' })).toBeVisible();
  }
});

test('部门详情显示完整的父部门和子部门名称', async () => {
  const parent = { id: 3, name: 'W'.repeat(120), parent_id: null, ancestors: '0' };
  const child = { id: 4, name: 'M'.repeat(120), parent_id: 3, ancestors: '0,3' };
  setupSession(true, (path) => {
    if (path.endsWith('/system/depts')) return json([parent, child]);
    expect(path).toBe('/api/v1/system/depts/3/descendants');
    return json([child]);
  });
  sessionStorage.setItem('makb.session', 'admin-session');
  const user = mount('/system/organization');
  await user.click(await screen.findByRole('button', { name: '部门' }));
  await user.click(await screen.findByRole('button', { name: parent.name }));
  const details = within(screen.getByRole('region', { name: '部门树' }));
  expect(details.getByRole('heading', { name: `${parent.name}的下级部门` })).toBeVisible();
  expect(await details.findByText(child.name, { selector: '.detail-list li' })).toBeVisible();
});

test('创建第二个工作空间后保留现有列表并显示创建回执', async () => {
  setupSession(true, (path, request) => {
    expect(path).toBe('/api/v1/workspaces');
    expect(request?.method).toBe('POST');
    return json({ id: 2, code: 'factory-b', name: '协作工厂' }, 201);
  });
  sessionStorage.setItem('makb.session', 'admin-session');
  const user = mount('/system/organization');
  await user.type(await screen.findByLabelText('企业名称'), '协作工厂');
  await user.type(screen.getByLabelText('工作空间编码', { exact: true }), 'factory-b');
  await user.click(screen.getByRole('button', { name: '建立工作空间' }));
  expect(await screen.findByText('企业工作空间已建立')).toBeVisible();
  const picker = screen.getByRole('combobox', { name: '企业工作空间' });
  expect(screen.getByText('协作工厂', { selector: '.ant-select-selection-item' })).toBeVisible();
  await user.click(picker);
  expect(await screen.findByText('精工制造', { selector: '.ant-select-item-option-content' })).toBeVisible();
});

test('系统设置仅展示掩码，保存其他字段时不会把掩码作为新 Key 提交', async () => {
  const handle = vi.fn((path: string, request?: RequestInit) => {
    if (path.endsWith('/test')) return json({ success: true });
    expect(new Headers(request?.headers).get('X-Workspace-Id')).toBe('1');
    if (request?.method === 'PUT') {
      expect(JSON.parse(String(request.body))).toEqual({ base_url: 'https://private.invalid/v1', model_name: 'factory-model' });
      return new Response(null, { status: 204 });
    }
    return json({ base_url: 'https://private.invalid/v1', model_name: 'factory-model', api_key_masked: '****4321', source: 'environment' });
  });
  setupSession(true, handle);
  sessionStorage.setItem('makb.session', 'admin-session');
  const user = mount('/system/settings');
  expect(await screen.findByText('****4321')).toBeVisible();
  expect(screen.getByLabelText(/^更新 API Key/)).toHaveValue('');
  await user.click(screen.getByRole('button', { name: '保存设置' }));
  expect(await screen.findByText('模型设置已保存')).toBeVisible();
  await user.click(await screen.findByRole('button', { name: '测试已保存的连接' }));
  expect(await screen.findByText('模型服务连接成功')).toBeVisible();
  expect(handle.mock.calls.some(([path]) => path.endsWith('/test'))).toBe(true);
});
