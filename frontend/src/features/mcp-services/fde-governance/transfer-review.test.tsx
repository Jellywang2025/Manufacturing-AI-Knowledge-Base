import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../../../app/App';

test('从其他工作空间的转存草案打开原资料时继续使用目标工作空间', async () => {
  const consultedWorkspaces: (string | null)[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input);
    const workspace = new Headers(options?.headers).get('X-Workspace-Id');
    if (path === '/api/v1/auth/me') return Response.json({
      user_id: 7, username: '实施管理员', workspace_id: null, is_fde_admin: true,
      permissions: [], data_scope: 'ALL',
    });
    if (path === '/api/v1/workspaces') return Response.json([
      { id: 1, code: 'a', name: '合成甲厂' },
      { id: 2, code: 'b', name: '合成乙厂' },
    ]);
    if (path === '/api/v1/services/mcp/fde/drafts/72') return Response.json({
      id: 72, kind: 'transfer', title: '转存过程附件到企业空间',
      status: 'CONFIRMED', applied_document_id: 17,
    });
    if (path === '/api/v1/knowledge/spaces') return Response.json([{ id: 56, name: '乙厂资料空间' }]);
    const directory = new URL(path, 'http://localhost');
    if (/^\/api\/v1\/knowledge\/spaces\/[^/]+\/documents$/.test(directory.pathname)) {
      expect(directory.pathname).toBe('/api/v1/knowledge/spaces/56/documents');
      expect(options?.method ?? 'GET').toBe('GET');
      expect([...directory.searchParams].sort()).toEqual([['limit', '20'], ['offset', '0']]);
      expect(workspace).toBe('2');
      return Response.json([
        { id: 18, filename: '第二份合成资料.pdf', can_read: false, can_download: false },
      ], { headers: { 'X-Total-Count': '1' } });
    }
    if (/^\/api\/v1\/knowledge\/documents\/(17|18)$/.test(path)) {
      consultedWorkspaces.push(workspace);
      return Response.json({
        id: Number(path.split('/').at(-1)), filename: '合成合同.pdf', space_id: 56,
        can_read: false, can_download: false,
      });
    }
    return Response.json([]);
  }));
  sessionStorage.setItem('makb.session', 'test-governance-session');
  render(<MemoryRouter initialEntries={['/services/mcp/fde?workspace=2&draft=72']}><App /></MemoryRouter>);
  const user = userEvent.setup();

  expect(await screen.findByText('转存过程附件到企业空间', { selector: 'h2' })).toBeVisible();
  await user.click(await screen.findByRole('link', { name: '打开已转存的企业资料' }));
  expect(await screen.findByRole('heading', { name: '企业资料库' })).toBeVisible();
  expect(screen.getByRole('combobox', { name: '企业工作空间' }).closest('.ant-select')).toHaveTextContent('合成乙厂');
  await waitFor(() => expect(consultedWorkspaces).toEqual(['2']));
  await user.click(await screen.findByRole('link', { name: /第二份合成资料.pdf/ }));
  await waitFor(() => expect(consultedWorkspaces).toEqual(['2', '2']));
  expect(screen.getByRole('combobox', { name: '企业工作空间' }).closest('.ant-select')).toHaveTextContent('合成乙厂');
});
