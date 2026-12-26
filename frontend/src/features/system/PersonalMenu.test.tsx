import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { PersonalMenu } from '../../layout/PersonalMenu';
import { createApi } from '../../lib/api';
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
