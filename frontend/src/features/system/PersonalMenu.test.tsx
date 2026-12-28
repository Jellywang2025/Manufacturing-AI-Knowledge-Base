import { QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { Notifications } from '../../layout/Notifications';
import { PersonalMenu } from '../../layout/PersonalMenu';
import { createApi, type Api } from '../../lib/api';
import { makeQueryClient, useMutation } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { WorkbenchTheme } from '../../theme/WorkbenchTheme';
import type { Profile } from './types';

const profile: Profile = { username: '陈经办', user_id: 41, workspace_id: 9, is_fde_admin: false,
  role_ids: [3], role_names: ['经办人'], dept_id: 2, dept_descendants: [], permissions: [] };

test('主动退出先取得服务器注销回执，再清理当前会话', async () => {
  let finish!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { finish = resolve; });
  const fetch = vi.fn(async () => response);
  const logout = vi.fn();
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<WorkbenchTheme><PersonalMenu profile={profile} api={createApi('test-session', 9)} onLogout={logout} /></WorkbenchTheme>);
  await user.click(screen.getByRole('button', { name: '个人中心' }));
  await user.click(screen.getByRole('menuitem', { name: '退出登录' }));
  expect(fetch).toHaveBeenCalledWith('/api/v1/auth/logout', expect.objectContaining({ method: 'POST' }));
  expect(logout).not.toHaveBeenCalled();
  await act(() => finish(new Response(null, { status: 204 })));
  expect(logout).toHaveBeenCalledTimes(1);
});

test('自主改密使用当前密码和新密码，确认口令只参与本地校验', async () => {
  const fetch = vi.fn<(path: string, options: RequestInit) => Promise<Response>>(
    async () => new Response(null, { status: 204 }),
  );
  const logout = vi.fn();
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<WorkbenchTheme><PersonalMenu profile={profile} api={createApi('test-session', 9)} onLogout={logout} /></WorkbenchTheme>);
  await user.click(screen.getByRole('button', { name: '个人中心' }));
  await user.click(screen.getByRole('menuitem', { name: '修改密码' }));
  const dialog = within(screen.getByRole('dialog', { name: '修改密码' }));
  await user.type(dialog.getByLabelText('当前密码'), 'unit-test-old-password');
  await user.type(dialog.getByLabelText('新密码', { exact: true }), 'unit-test-new-password');
  const confirmation = dialog.getByLabelText('确认新密码');
  await user.type(confirmation, 'unit-test-mismatch');
  await user.click(dialog.getByRole('button', { name: '保存密码' }));
  expect(await dialog.findByText('两次输入的新密码不一致。')).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
  await user.clear(confirmation);
  await user.type(confirmation, 'unit-test-new-password');
  await user.click(dialog.getByRole('button', { name: '保存密码' }));
  expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/auth/change-password');
  expect(JSON.parse(String(fetch.mock.calls[0]?.[1].body))).toEqual({
    old_password: 'unit-test-old-password', new_password: 'unit-test-new-password',
  });
  expect(logout).toHaveBeenCalledTimes(1);
});

const syncNotice = '/api/v1/ingestion/batches?status=failed&limit=50&offset=0';
const authWrites = [
  { name: '退出登录', path: '/api/v1/auth/logout' },
  { name: '修改密码', path: '/api/v1/auth/change-password' },
] as const;

function OrdinaryWrite({ api }: { api: Api }) {
  const action = useMutation();
  return <button disabled={action.pending} onClick={() => void action.run(async () => {
    await api('/test/write', { method: 'POST' });
  }, '')}>普通保存</button>;
}

async function openActiveNotifications(writePath: string) {
  const client = makeQueryClient();
  const trace: string[] = [];
  const scope = new AbortController();
  const workspace = { id: 9, name: '合成空间', code: 'unit-test-workspace' };
  const api = createApi('test-session', workspace.id, undefined, scope.signal);
  let finish!: (reply: Response) => void;
  let sessionEnded = false;
  const response = new Promise<Response>((resolve) => { finish = resolve; });
  const fetch = vi.fn(async (path: string, options: RequestInit) => {
    if (path === syncNotice && options.method === 'GET') {
      trace.push(sessionEnded ? '原会话通知请求' : '通知请求');
      return sessionEnded ? Response.json({ detail: '原会话已失效' }, { status: 401 }) : Response.json([]);
    }
    if (path === writePath && options.method === 'POST') {
      trace.push('提交');
      return response;
    }
    throw new Error(`非预期请求 ${options.method} ${path}`);
  });
  vi.stubGlobal('fetch', fetch);
  const logout = vi.fn(() => { trace.push('退出回调'); });
  const context: PageContext = {
    api, profile, workspace, workspaces: [workspace], token: 'test-session', signal: scope.signal,
    wrongWorkspace: false, allows: (permission) => permission === 'ingestion:read', logout,
    onWorkspaceCreated: vi.fn(), reportDownload: vi.fn(),
    attachmentTransfer: { download: vi.fn(), upload: vi.fn() },
    libraryTransfer: { download: vi.fn(), preview: vi.fn(), upload: vi.fn() },
  };
  const stopTrace = client.getQueryCache().subscribe((event) => {
    if (event.type === 'updated' && event.query.queryKey[0] === 'notifications' && event.action.type === 'invalidate') {
      trace.push('刷新活跃通知');
    }
  });
  render(<MemoryRouter><QueryClientProvider client={client}><WorkbenchTheme>
    <PersonalMenu profile={profile} api={api} onLogout={logout} />
    <Notifications context={context} open={false} toggle={() => undefined} icon={null} />
    {writePath === '/api/v1/test/write' && <OrdinaryWrite api={api} />}
  </WorkbenchTheme></QueryClientProvider></MemoryRouter>);
  await waitFor(() => {
    expect(trace).toEqual(['通知请求']);
    expect(client.isFetching({ queryKey: ['notifications'] })).toBe(0);
    expect(client.getQueryCache().find({ queryKey: ['notifications', '41:9', 'sync'] })?.isActive()).toBe(true);
  });
  return {
    fetch, logout, trace, stopTrace,
    async reply(status: number, endsSession = false) {
      await act(async () => {
        sessionEnded = endsSession;
        trace.push('服务端回执');
        finish(status === 204 ? new Response(null, { status }) : Response.json({ detail: '合成服务拒绝' }, { status }));
      });
    },
  };
}

async function submitAccountAction(name: typeof authWrites[number]['name']) {
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '个人中心' }));
  await user.click(screen.getByRole('menuitem', { name }));
  if (name === '修改密码') {
    const form = within(screen.getByRole('dialog', { name }));
    await user.type(form.getByLabelText('当前密码'), 'unit-test-old-password');
    await user.type(form.getByLabelText('新密码', { exact: true }), 'unit-test-new-password');
    await user.type(form.getByLabelText('确认新密码'), 'unit-test-new-password');
    await user.click(form.getByRole('button', { name: '保存密码' }));
  }
  return user;
}

test.each(authWrites)('$name成功后，仍挂载的活跃通知不得收到额外请求', async ({ path, name }) => {
  const fixture = await openActiveNotifications(path);
  try {
    await submitAccountAction(name);
    expect(fixture.fetch).toHaveBeenCalledWith(path, expect.objectContaining({ method: 'POST' }));
    expect(fixture.trace).toEqual(['通知请求', '提交']);
    expect(fixture.logout).not.toHaveBeenCalled();
    await fixture.reply(204, true);
    expect(fixture.logout).toHaveBeenCalledTimes(1);
    // 留在同一真实查询客户端，独立于父层何时完成卸载。
    expect(screen.getByRole('button', { name: '通知消息中心' })).toBeInTheDocument();
    expect(fixture.trace).toEqual(['通知请求', '提交', '服务端回执', '退出回调']);
  } finally { fixture.stopTrace(); }
});

test.each(authWrites)('$name请求在途不能重复提交，服务端失败保留错误且不退出', async ({ path, name }) => {
  const fixture = await openActiveNotifications(path);
  try {
    const user = await submitAccountAction(name);
    if (name === '修改密码') {
      const dialog = within(screen.getByRole('dialog', { name }));
      const submit = dialog.getByRole('button', { name: '保存密码' });
      expect(submit).toBeDisabled();
      await user.click(submit);
    } else {
      await user.click(screen.getByRole('button', { name: '个人中心' }));
      const submit = screen.getByRole('menuitem', { name });
      expect(submit).toHaveAttribute('aria-disabled', 'true');
      await user.click(submit);
    }
    expect(fixture.fetch.mock.calls.filter(([url]) => url === path)).toHaveLength(1);
    expect(fixture.logout).not.toHaveBeenCalled();
    await fixture.reply(409);
    expect(await screen.findByText('合成服务拒绝')).toBeVisible();
    expect(fixture.logout).not.toHaveBeenCalled();
    expect(fixture.trace).toEqual(['通知请求', '提交', '服务端回执']);
  } finally { fixture.stopTrace(); }
});

test('同一活跃通知仍在普通写入成功后刷新', async () => {
  const fixture = await openActiveNotifications('/api/v1/test/write');
  try {
    await userEvent.setup().click(screen.getByRole('button', { name: '普通保存' }));
    await fixture.reply(204);
    expect(fixture.trace).toEqual(['通知请求', '提交', '服务端回执', '刷新活跃通知', '通知请求']);
    expect(fixture.logout).not.toHaveBeenCalled();
  } finally { fixture.stopTrace(); }
});
