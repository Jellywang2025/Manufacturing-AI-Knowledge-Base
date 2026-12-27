import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../lib/api';
import { BrowserSearchProvider } from '../../lib/use-optional-search';
import { WorkbenchTheme } from '../../theme/WorkbenchTheme';
import { Organization } from './Organization';

const workspace = { id: 1, code: 'synthetic', name: '合成验收空间' };
const defaultDept = { id: 30, name: '现行部门', ancestors: '0', parent_id: null, is_active: true };
const defaultRole = { id: 31, name: '现行角色', code: 'default', data_scope: 'ALL', custom_dept_ids: [], permissions: [] };
const examples = [
  { section: 'departments', path: 'depts', title: '部门状态', label: '合成部门',
    record: { id: 2, name: '合成部门', ancestors: '0', parent_id: null } },
  { section: 'roles', path: 'roles', title: '角色状态', label: '合成角色',
    record: { ...defaultRole, id: 2, name: '合成角色', code: 'secondary' } },
  { section: 'users', path: 'users', title: '用户状态', label: '合成用户',
    record: { id: 2, username: '合成用户', dept_id: 30, role_ids: [31] } },
] as const;

test.each(examples)('1328 组织删除 $label 后可按状态查回且不污染表单选项', async ({ section, path, title, label, record }) => {
  const route = '/api/v1/system/' + path;
  let deleted = false;
  const requests: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url === route + '/2' && init?.method === 'DELETE') {
      expect(deleted).toBe(false);
      deleted = true;
      return new Response(null, { status: 204 });
    }
    if (url === route || url.startsWith(route + '?')) {
      requests.push(url);
      const status = new URL(url, 'http://localhost').searchParams.get('status');
      const reference = path === 'depts' ? [defaultDept] : path === 'roles' ? [defaultRole] : [];
      if (status === 'deleted') return Response.json(deleted ? [{ ...record, is_active: false, deleted_at: '2026-12-26' }] : []);
      if (status === 'disabled') return Response.json([]);
      return Response.json(deleted ? reference : [...reference, { ...record, is_active: true }]);
    }
    if (url === '/api/v1/system/depts') return Response.json([defaultDept]);
    if (url === '/api/v1/system/roles') return Response.json([defaultRole]);
    if (url === '/api/v1/system/permissions') return Response.json([]);
    throw new Error(url);
  }));
  render(<WorkbenchTheme><MemoryRouter initialEntries={['/system/organization?section=' + section]}><BrowserSearchProvider>
    <Organization api={createApi('synthetic-org', workspace.id)}
      profile={{ workspace_id: 1, user_id: 100, username: '合成管理员', is_fde_admin: true, dept_id: 30,
        dept_descendants: [], role_ids: [], permissions: [] }}
      workspace={workspace} workspaces={[workspace]} onWorkspaceCreated={() => {}} />
  </BrowserSearchProvider></MemoryRouter></WorkbenchTheme>);
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: label + '更多操作' }));
  await user.click(await screen.findByRole('menuitem', { name: '删除' }));
  const confirm = await screen.findByRole('dialog', { name: '删除' + label });
  await user.click(within(confirm).getByRole('button', { name: '确认删除' }));
  await waitFor(() => expect(screen.queryByText(label)).not.toBeInTheDocument());
  expect(requests[0]).toBe(route);
  const filter = screen.getByRole('combobox', { name: title });
  await user.selectOptions(filter, 'disabled');
  await waitFor(() => expect(requests).toContain(route + '?status=disabled'));
  await user.selectOptions(filter, 'active');
  await waitFor(() => expect(requests).toContain(route + '?status=active'));
  await user.selectOptions(filter, 'deleted');
  await waitFor(() => expect(requests).toContain(route + '?status=deleted'));
  const row = await screen.findByRole('row', { name: new RegExp(label) });
  expect(within(row).getByText('已删除')).toBeVisible();
  expect(within(row).queryByRole('button', { name: label + '更多操作' })).not.toBeInTheDocument();
  if (section === 'departments') {
    await user.click(screen.getByRole('button', { name: '新建部门' }));
    const drawer = await screen.findByRole('dialog', { name: '新建部门' });
    expect(await within(drawer).findByRole('option', { name: defaultDept.name })).toBeInTheDocument();
    expect(within(drawer).queryByRole('option', { name: label })).not.toBeInTheDocument();
  }
});
