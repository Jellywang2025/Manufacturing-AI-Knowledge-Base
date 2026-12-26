import { QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import { Notifications } from '../src/layout/Notifications';
import type { Api } from '../src/lib/api';
import { makeQueryClient } from '../src/lib/use-resource';
import type { PageContext } from '../src/routes/page';

test('撤回落仓读取后清除通知、取消在途查询，重开和恢复授权均不复用旧结果', async () => {
  const client = makeQueryClient();
  const workspace = { id: 2, name: '合成二厂', code: 'test-two' };
  let late: (() => void) | undefined;
  let requestSignal: AbortSignal | undefined;
  let syncReads = 0;
  const counts = new Headers({ 'X-Total-Count': '1' });
  const fetcher = vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
    if (path.includes('/data-gaps')) {
      options?.headers?.(counts);
      return [];
    }
    if (!path.includes('/batches')) throw new Error(path);
    const attempt = ++syncReads;
    if (attempt === 4) throw new Error('合成来源暂时不可用');
    const data = [{ batch_id: attempt, status: 'failed', datasource_id: 7, source_system: '合成源' }];
    if (attempt !== 2) return data;
    requestSignal = options?.signal;
    return new Promise((resolve) => { late = () => resolve(data); });
  });
  const profile = {
    user_id: 8, username: 'reader', workspace_id: 2, is_fde_admin: false,
    dept_id: null, dept_descendants: [], role_ids: [], role_names: [], permissions: [],
  };
  function fixture(canRead: boolean, open = true, canReadGap = true) {
    const context: PageContext = {
      profile, workspace, workspaces: [workspace], token: 'test', wrongWorkspace: false,
      signal: new AbortController().signal,
      logout: vi.fn(), onWorkspaceCreated: vi.fn(),
      attachmentTransfer: { download: vi.fn(), upload: vi.fn() },
      libraryTransfer: { download: vi.fn(), preview: vi.fn(), upload: vi.fn() },
      reportDownload: vi.fn(),
      api: fetcher as Api, allows: (permission: string) =>
        (canReadGap && permission === 'ingestion:gap:read') || (canRead && permission === 'ingestion:read'),
    };
    return <MemoryRouter><QueryClientProvider client={client}>
      <Notifications context={context} open={open} toggle={() => undefined} icon={null} />
    </QueryClientProvider></MemoryRouter>;
  }
  const ui = render(fixture(true));
  expect(await screen.findByRole('link', { name: /批次 1/ })).toBeVisible();
  expect(await screen.findByRole('link', { name: /未关闭 Data Gap/ })).toBeVisible();
  act(() => { void client.invalidateQueries({ queryKey: ['notifications'] }); });
  await waitFor(() => expect(late).toBeTypeOf('function'));

  ui.rerender(fixture(false));
  expect(screen.queryByRole('link', { name: /批次/ })).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: /未关闭 Data Gap/ })).toBeVisible();
  await waitFor(() => expect(requestSignal?.aborted).toBe(true));
  expect(client.getQueryCache().findAll({ queryKey: ['notifications'] })
    .some((item) => item.queryKey.includes('sync'))).toBe(false);
  await act(async () => { late?.(); });
  ui.rerender(fixture(false, false));
  fireEvent.click(screen.getByRole('button', { name: '通知消息中心' }));
  ui.rerender(fixture(false));
  expect(screen.queryByRole('link', { name: /批次/ })).not.toBeInTheDocument();
  expect(syncReads).toBe(2);

  ui.rerender(fixture(true));
  expect(await screen.findByRole('link', { name: /批次 3/ })).toBeVisible();
  expect(screen.queryByRole('link', { name: /批次 [12]/ })).not.toBeInTheDocument();
  act(() => { void client.invalidateQueries({ queryKey: ['notifications'] }); });
  expect(await screen.findByText('部分通知暂时无法读取')).toBeVisible();

  ui.rerender(fixture(false, false, false));
  const bell = screen.getByRole('button', { name: '通知消息中心' });
  await waitFor(() => expect(bell.closest('.ant-badge')?.querySelector('.ant-badge-dot')).toBeNull());
  fireEvent.click(bell);
  ui.rerender(fixture(false, true, false));
  expect(await screen.findByText('没有待处理通知')).toBeVisible();
  expect(screen.queryByText('部分通知暂时无法读取')).not.toBeInTheDocument();
  expect(syncReads).toBe(4);
});

test('FDE 从指定企业的通知打开复核，资料空间失效后不改用另一个资料空间', async () => {
  sessionStorage.setItem('makb.session', 'fde-fixture');
  let available = true;
  const profile = {
    user_id: 8, is_fde_admin: true, username: 'fde', workspace_id: null, permissions: [],
    dept_id: null, role_ids: [], dept_descendants: [],
  };
  const fetcher = vi.fn(async (input: string, init?: RequestInit) => {
    const { pathname } = new URL(input, 'http://localhost');
    if (pathname === '/api/v1/auth/me') return Response.json(profile);
    if (pathname === '/api/v1/workspaces') return Response.json([
      { id: 1, name: '合成甲厂', code: 'alpha' }, { id: 2, name: '合成乙厂', code: 'beta' },
    ]);
    expect(new Headers(init?.headers).get('X-Workspace-Id')).toBe('2');
    if (pathname === '/api/v1/knowledge/spaces') return Response.json([
      ...(available ? [{ id: 31, name: '即将失效的空间' }] : []), { id: 32, name: '其他资料空间' },
    ]);
    if (pathname.endsWith('/31/review-items')) {
      return Response.json([{ document_id: 75, can_review: true, status: 'PENDING' }]);
    }
    return Response.json([], { headers: { 'X-Total-Count': '0' } });
  });
  vi.stubGlobal('fetch', fetcher);
  await import('../src/features/knowledge/library/Library');
  render(<MemoryRouter initialEntries={['/services/mcp/fde?workspace=2']}><App /></MemoryRouter>);
  fireEvent.click(await screen.findByRole('button', { name: '通知消息中心' }));
  const notice = await screen.findByRole('link', { name: '即将失效的空间 · 待复核 OCR（1）' });
  expect(notice).toHaveAttribute('href', '/knowledge/library?space=31&review=1&workspace=2');
  available = false;
  fireEvent.click(notice);
  expect(await screen.findByText('指定的资料空间已不可用或您无权访问。')).toBeVisible();
  expect(fetcher.mock.calls.some(([path]) => path.includes('/spaces/32/documents'))).toBe(false);
  for (const [, options] of fetcher.mock.calls.filter(([path]) => path.includes('/knowledge/spaces'))) {
    expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('2');
  }
});
