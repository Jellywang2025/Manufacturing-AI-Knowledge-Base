import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../lib/api';
import { WorkbenchTheme } from '../../theme/WorkbenchTheme';
import { AuditPanel, TokensPanel } from './TokensAndAudit';

test('令牌签发回执只展示一次，确认吊销后列表刷新', async () => {
  let issued = false;
  let revoked = false;
  const issuedToken = 'synthetic-unit-test-token';
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input);
    if (path.endsWith('/system/users')) return Response.json([{ id: 9, username: '陈经办' }]);
    if (path.endsWith('/system/roles')) return Response.json([]);
    if (path.endsWith('/system/mcp-tokens') && options?.method === 'POST') {
      expect(JSON.parse(String(options.body))).toMatchObject({ name: '业务查阅', bound_user_id: 9 });
      issued = true;
      return Response.json({ plain_token: issuedToken });
    }
    if (path.endsWith('/system/mcp-tokens/41/revoke') && options?.method === 'POST') {
      revoked = true;
      return new Response(null, { status: 204 });
    }
    if (path.endsWith('/system/mcp-tokens')) return Response.json(issued ? [{
      id: 41, name: '业务查阅', token_mask: '****test',
      expires_at: '2099-09-17T00:00:00Z', revoked_at: revoked ? '2026-12-24T00:00:00Z' : null,
    }] : []);
    throw new Error(`未预期的请求 ${path}`);
  });
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<WorkbenchTheme><TokensPanel api={createApi('test-session', 7)} /></WorkbenchTheme>);
  await user.type(await screen.findByLabelText('令牌名称'), '业务查阅');
  await user.selectOptions(screen.getByLabelText('企业用户'), '9');
  await user.type(screen.getByLabelText('有效期至'), '2099-09-17T08:00');
  await user.click(screen.getByRole('button', { name: '签发令牌' }));
  const receipt = await screen.findByRole('dialog', { name: '保存新签发的令牌' });
  expect(within(receipt).getByLabelText('令牌明文')).toHaveValue(issuedToken);
  await user.click(within(receipt).getByRole('button', { name: '关闭' }));
  expect(screen.queryByDisplayValue(issuedToken)).not.toBeInTheDocument();
  await user.click(await screen.findByRole('button', { name: '吊销业务查阅' }));
  await user.click(within(screen.getByRole('dialog', { name: '吊销令牌' })).getByRole('button', { name: '确认吊销' }));
  expect(await screen.findByText('已吊销')).toBeVisible();
  expect(screen.queryByRole('button', { name: '吊销业务查阅' })).not.toBeInTheDocument();
});

test('审计刷新显示组织生命周期动作的中文名称', async () => {
  const fetch = vi.fn(async () => Response.json([{ id: 1, user_id: 18, resource_id: 21,
    action: 'user.disable', created_at: '2026-12-25T09:30:00Z' }]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<WorkbenchTheme><AuditPanel api={createApi('test-session', 7)} /></WorkbenchTheme>);
  expect(await screen.findByText('停用企业用户')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '刷新日志' }));
  expect(await screen.findByText('停用企业用户')).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
});
