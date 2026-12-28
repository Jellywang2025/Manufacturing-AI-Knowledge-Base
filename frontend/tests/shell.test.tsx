import { focusManager } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

test('窄行域可看到获授权菜单，但内容深链拒绝且不读取映射', async () => {
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/auth/me')) return Response.json({
      workspace_id: 1, user_id: 2, username: '经办人', is_fde_admin: false,
      permissions: ['ontology:mapping:read'], data_scope: 'SELF_ONLY',
      role_ids: [], dept_id: null, dept_descendants: [],
    });
    if (url.endsWith('/workspaces')) return Response.json([{ id: 1, code: 'a', name: '甲厂' }]);
    return Response.json({}, { status: 403 });
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'synthetic-session');
  render(<MemoryRouter initialEntries={['/data/mapping']}><App /></MemoryRouter>);
  const menu = within(await screen.findByRole('navigation', { name: '工作台导航' }));
  expect(menu.getByRole('link', { name: '对象与表映射' })).toBeVisible();
  expect(screen.getByText('403')).toBeVisible();
  expect(fetch.mock.calls.some(([url]) => url.includes('/ontology/mappings'))).toBe(false);
});

test('撤回现有操作码时清除已打开的业务页签并在深链拦截', async () => {
  let allowed = true;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/auth/me')) return Response.json({
      workspace_id: 1, user_id: 2, username: '经办人', is_fde_admin: false,
      permissions: allowed ? ['ontology:mapping:read', 'knowledge:read'] : ['knowledge:read'],
      data_scope: 'ALL', role_ids: [], dept_id: null, dept_descendants: [],
    });
    if (url.endsWith('/workspaces')) return Response.json([{ id: 1, code: 'a', name: '甲厂' }]);
    if (url.endsWith('/ontology/mappings/templates')) return Response.json({ objects: [], paths: [] });
    return Response.json([]);
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'synthetic-session');
  render(<MemoryRouter initialEntries={['/data/mapping']}><App /></MemoryRouter>);
  expect(await screen.findByRole('heading', { name: '对象与表映射', level: 1 })).toBeVisible();
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('/ontology/mappings'))).toBe(true));
  expect(screen.getByRole('tab', { name: '对象与表映射' })).toBeVisible();
  const requests = fetch.mock.calls.filter(([url]) => url.includes('/ontology/mappings')).length;
  allowed = false;
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });
  expect(await screen.findByText('403', { exact: true })).toBeVisible();
  const menu = within(screen.getByRole('navigation', { name: '工作台导航' }));
  expect(menu.queryByRole('link', { name: '对象与表映射' })).not.toBeInTheDocument();
  expect(screen.queryByRole('tab', { name: '对象与表映射' })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(([url]) => url.includes('/ontology/mappings'))).toHaveLength(requests);
  focusManager.setFocused(undefined);
});
