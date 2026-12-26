import { QueryClientProvider } from '@tanstack/react-query';
import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import { Notifications, refreshWorkbenchNotifications } from '../src/layout/Notifications';
import { WorkbenchTabs } from '../src/layout/WorkbenchTabs';
import { ApiError, type Api } from '../src/lib/api';
import { makeQueryClient } from '../src/lib/use-resource';
import type { PageContext } from '../src/routes/page';

const notificationPaths = {
  drafts: '/services/mcp/fde/drafts',
  ocr: '/knowledge/spaces',
  gaps: '/ingestion/data-gaps',
  sync: '/ingestion/batches',
};

function openNotifications(result: (path: string, options?: Parameters<Api>[1]) => Promise<unknown>, workbench = false) {
  const client = makeQueryClient();
  const fetcher = vi.fn(result);
  const workspace = { id: 2, name: '合成二厂', code: 'plant-two' };
  const context: PageContext = {
    profile: { user_id: 8, workspace_id: null, username: 'fde', is_fde_admin: true,
      role_ids: [], dept_id: null, dept_descendants: [], permissions: [] },
    workspace, workspaces: [workspace], token: 'test', wrongWorkspace: false,
    signal: new AbortController().signal, logout: vi.fn(), onWorkspaceCreated: vi.fn(),
    attachmentTransfer: { download: vi.fn(), upload: vi.fn() },
    libraryTransfer: { download: vi.fn(), preview: vi.fn(), upload: vi.fn() },
    reportDownload: vi.fn(), api: fetcher as Api, allows: () => true,
  };
  function Tray() {
    const [open, setOpen] = useState(false);
    return <>
      {workbench && <WorkbenchTabs profile={context.profile} home="/system/organization" wrongWorkspace={false}
        reload={() => { void refreshWorkbenchNotifications(client, context); }} />}
      <Notifications context={context} open={open} toggle={() => setOpen((value) => !value)} icon={null} />
    </>;
  }
  render(<MemoryRouter initialEntries={workbench ? ['/system/organization'] : undefined}>
    <QueryClientProvider client={client}><Tray /></QueryClientProvider>
  </MemoryRouter>);
  return { client, fetcher, bell: () => screen.getByRole('button', { name: '通知消息中心' }) };
}

function readNotifications(path: string, options?: Parameters<Api>[1]) {
  if (path.includes('/review-items')) return [{ document_id: 9, status: 'PENDING', can_review: true }];
  if (path === notificationPaths.ocr) return [{ id: 7, name: '需核对资料室' }];
  if (path.startsWith(notificationPaths.sync)) {
    return [{ batch_id: 17, source_system: '企业订单源', status: 'failed', datasource_id: 3 }];
  }
  options?.headers?.(new Headers({ 'X-Total-Count': '1' }));
  return [];
}

test.each([
  ['drafts', /待审 FDE 治理草案/], ['ocr', /需核对资料室/],
  ['gaps', /未关闭 Data Gap/], ['sync', /企业订单源/],
] as const)('服务端禁止 %s 后清除旧通知且不受原 Profile 触发重试', async (source, name) => {
  let denied = false;
  const target = notificationPaths[source];
  const { bell, client, fetcher } = openNotifications(async (path, options) => {
    if (denied && (path === target || path.startsWith(target + '?'))) throw new ApiError(403, '权限已收回');
    return readNotifications(path, options);
  });
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name })).toBeVisible();
  denied = true;
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  await waitFor(() => expect(screen.queryByRole('link', { name })).not.toBeInTheDocument());
  expect(screen.getByRole('link', { name: source === 'gaps' ? /待审 FDE 治理草案/ : /未关闭 Data Gap/ })).toBeVisible();
  const reads = () => fetcher.mock.calls.filter(([path]) => path === target || path.startsWith(target + '?')).length;
  const deniedReads = reads();
  fireEvent.click(bell());
  fireEvent.click(bell());
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  expect(reads()).toBe(deniedReads);
  expect(screen.queryByRole('link', { name })).not.toBeInTheDocument();
});

test.each([
  ['drafts', /待审 FDE 治理草案/, /待审 FDE 治理草案（2）/],
  ['ocr', /需核对资料室/, /新获权资料室/],
  ['gaps', /未关闭 Data Gap/, /未关闭 Data Gap（4）/],
  ['sync', /企业订单源/, /获权后同步源 · 同步失败 · 批次 78/],
] as const)('R6 工作台明确刷新后重新读取恢复授权的 %s', async (source, name, restored) => {
  let access = 'initial';
  const target = notificationPaths[source];
  const isTarget = (path: string) => path === target || path.startsWith(target + '?');
  const { bell, client, fetcher } = openNotifications(async (path, options) => {
    if (isTarget(path)) {
      if (access === 'denied') throw new ApiError(403, '权限已收回');
      if (access === 'restored') {
        if (source === 'ocr') return [{ id: 7, name: '新获权资料室' }];
        if (source === 'sync') return [{ batch_id: 78, source_system: '获权后同步源', status: 'failed', datasource_id: 3 }];
        options?.headers?.(new Headers({ 'X-Total-Count': '2' }));
        return [];
      }
    }
    return readNotifications(path, options);
  }, true);
  fireEvent.click(bell());
  const before = await screen.findByRole('link', { name });
  access = 'denied';
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  await waitFor(() => expect(before).not.toBeInTheDocument());
  const reads = () => fetcher.mock.calls.filter(([path]) => isTarget(path)).length;
  const afterDenial = reads();
  fireEvent.click(bell());
  fireEvent.click(bell());
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  expect(reads()).toBe(afterDenial);
  expect(await screen.findByRole('link', { name: source === 'gaps' ? /待审 FDE 治理草案/ : /未关闭 Data Gap/ })).toBeVisible();
  fireEvent.click(bell());
  async function refresh() {
    fireEvent.click(screen.getByRole('button', { name: '页签操作' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '刷新当前页' }));
  }
  await refresh();
  await waitFor(() => expect(reads()).toBe(afterDenial + 1));
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: source === 'gaps' ? /待审 FDE 治理草案/ : /未关闭 Data Gap/ })).toBeVisible();
  expect(screen.queryByRole('link', { name })).not.toBeInTheDocument();
  expect(reads()).toBe(afterDenial + 1);
  fireEvent.click(bell());
  access = 'restored';
  await refresh();
  await waitFor(() => expect(reads()).toBeGreaterThan(afterDenial + 1));
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: restored })).toBeVisible();
  expect(before).not.toBeInTheDocument();
});

test('操作码未变时重开通知，按新资料访问权撤下名称和计数', async () => {
  let access: 'initial' | 'late' | 'empty' | 'granted' = 'initial';
  let oldSignal: AbortSignal | undefined;
  let resolveOld: (() => void) | undefined;
  const { bell, client } = openNotifications(async (path, options) => {
    if (path.includes('/review-items')) {
      if (access === 'late') {
        oldSignal = options?.signal;
        return new Promise((resolve) => { resolveOld = () => resolve(readNotifications(path, options)); });
      }
      if (access === 'empty') return [];
    }
    return readNotifications(path, options);
  });
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: '需核对资料室 · 待复核 OCR（1）' })).toBeVisible();
  access = 'late';
  act(() => { void client.invalidateQueries({ queryKey: ['notifications', '8:2', 'ocr'], exact: true }); });
  await waitFor(() => expect(resolveOld).toBeTypeOf('function'));
  fireEvent.click(bell());
  access = 'empty';
  fireEvent.click(bell());
  await waitFor(() => expect(oldSignal?.aborted).toBe(true));
  await act(async () => { resolveOld?.(); });
  await waitFor(() => expect(screen.queryByRole('link', { name: /需核对资料室/ })).not.toBeInTheDocument());
  expect(await screen.findByRole('link', { name: /未关闭 Data Gap/ })).toBeVisible();
  fireEvent.click(bell());
  access = 'granted';
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: '需核对资料室 · 待复核 OCR（1）' })).toBeVisible();
});

test('资料队列临时故障保留其他可读空间，明确拒绝则停止该通知来源', async () => {
  let mode: 'ready' | 'temporary' | 'forbidden' = 'ready';
  const { bell, client, fetcher } = openNotifications(async (path, options) => {
    if (path === notificationPaths.ocr) return [
      { id: 7, name: '需核对资料室' }, { id: 8, name: '其他可读资料室' },
    ];
    if (path.endsWith('/7/review-items') && mode !== 'ready') {
      throw new ApiError(mode === 'temporary' ? 503 : 403, '合成服务回执');
    }
    return readNotifications(path, options);
  });
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: /需核对资料室/ })).toBeVisible();
  mode = 'temporary';
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  expect(await screen.findByText('部分通知暂时无法读取')).toBeVisible();
  expect(screen.getByRole('link', { name: /其他可读资料室/ })).toBeVisible();
  expect(screen.queryByRole('link', { name: /需核对资料室/ })).not.toBeInTheDocument();
  mode = 'forbidden';
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }); });
  await waitFor(() => expect(screen.queryByRole('link', { name: /资料室/ })).not.toBeInTheDocument());
  const reads = () => fetcher.mock.calls.filter(([path]) => path.startsWith(notificationPaths.ocr)).length;
  const before = reads();
  fireEvent.click(bell());
  fireEvent.click(bell());
  expect(await screen.findByRole('link', { name: /未关闭 Data Gap/ })).toBeVisible();
  expect(reads()).toBe(before);
});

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
