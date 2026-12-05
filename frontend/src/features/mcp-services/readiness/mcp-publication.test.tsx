import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../../../app/App';

// AC-05。页面地址已冻结。下列管理 API 路径、权限码及请求和回执字段均为拟定。
const workspace = { id: 31, code: 'pump-shop', name: '脱敏泵厂' };
const publication = '/api/v1/services/mcp/publication';
const readiness = '/api/v1/services/mcp/readiness';
const audit = '/api/v1/system/audit-logs';
const gap = '出库单 AC05-SH-1 缺签收日期';
const restriction = '仅依据可查签收记录统计';
type Status = 'red' | 'yellow' | 'green';

function openPublication(status: Status) {
  let published = false;
  const publishAttempts: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).split('?')[0];
    const method = options?.method ?? 'GET';
    if (path === '/api/v1/auth/me') return Response.json({
      user_id: 9, username: '实施管理员', workspace_id: workspace.id, is_fde_admin: true,
      data_scope: 'ALL', role_ids: [], permissions: ['mcp:publish', 'system:audit:read'],
    });
    if (path === '/api/v1/workspaces') return Response.json([workspace]);
    const headers = new Headers(options?.headers);
    expect(headers.get('X-Workspace-Id')).toBe(String(workspace.id));
    expect(headers.get('Authorization')).toBe('Bearer ui-test-session');
    if (path === readiness) return Response.json({
      status, published,
      blockers: status === 'red' ? [{ code: 'unconfirmed_ruling', message: '交付数量口径尚未确认' }] : [],
      warnings: status === 'yellow' ? [{ code: 'missing_receipt_date', message: gap, limitation: restriction }] : [],
      tools: [{ name: 'query_orders', label: '订单跟进', status }],
    });
    if (path === publication && method === 'PUT') {
      const payload = JSON.parse(String(options?.body));
      publishAttempts.push(payload);
      if (status === 'red' || (status === 'yellow' && payload.confirm_warnings !== true)) {
        return Response.json({ detail: '当前就绪状态禁止直接发布' }, { status: 409 });
      }
      published = payload.published === true;
      return new Response(null, { status: 204 });
    }
    if (path === audit) return Response.json([
      { id: 80, created_at: '2026-05-18T08:00:00Z', user_id: 15, mcp_token_id: 42,
        action: 'mcp.call.query_orders.allowed', resource_id: null },
      { id: 81, created_at: '2026-05-18T08:05:00Z', user_id: 15, mcp_token_id: 42,
        action: 'mcp.call.supplement_settlement.denied', resource_id: null },
    ]);
    if (path === '/api/v1/system/mcp-tokens') return Response.json([]);
    throw new Error(`未预期的工作台请求 ${method} ${path}`);
  }));
  sessionStorage.setItem('makb.session', 'ui-test-session');
  render(<MemoryRouter initialEntries={['/services/mcp']}><App /></MemoryRouter>);
  return { publishAttempts, user: userEvent.setup() };
}

async function publicationPage() {
  await screen.findByRole('heading', { name: 'MCP 服务发布' });
  return within(screen.getByRole('main'));
}

test('AC-05 红灯时从正式工作台页面看到具体阻断且无法发布', async () => {
  const { publishAttempts } = openPublication('red');
  const main = await publicationPage();
  expect(await main.findByText('交付数量口径尚未确认')).toBeVisible();
  expect(main.getByText(/红灯|禁止发布/)).toBeVisible();
  const controls = main.queryAllByRole('button', { name: /^(确认)?发布(企业 MCP)?$/ });
  for (const control of controls) expect(control).toBeDisabled();
  expect(publishAttempts).toHaveLength(0);
});

test('AC-05 黄灯查看具体缺口和每次调用限制，取消后仍未发布，确认后才发布', async () => {
  const { publishAttempts, user } = openPublication('yellow');
  const main = await publicationPage();
  expect(await main.findByText(gap, { exact: false })).toBeVisible();
  await user.click(main.getByRole('button', { name: /^(申请)?发布(企业 MCP)?$/ }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText(restriction, { exact: false })).toBeVisible();
  expect(within(dialog).getByText(/每次调用/)).toBeVisible();
  await user.click(within(dialog).getByRole('button', { name: '取消' }));
  expect(publishAttempts).toHaveLength(0);
  await user.click(main.getByRole('button', { name: /^(申请)?发布(企业 MCP)?$/ }));
  await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /确认发布/ }));
  expect(publishAttempts).toEqual([{ published: true, confirm_warnings: true }]);
  expect(await main.findByText('已发布')).toBeVisible();
});

test('AC-05 绿灯可正常发布，发布后展示企业令牌接入说明和成功、拒绝两类调用审计', async () => {
  const { publishAttempts, user } = openPublication('green');
  const main = await publicationPage();
  expect(await main.findByText(/绿灯|可以发布/)).toBeVisible();
  await user.click(main.getByRole('button', { name: /^(申请)?发布(企业 MCP)?$/ }));
  const confirm = screen.queryByRole('dialog');
  if (confirm) await user.click(within(confirm).getByRole('button', { name: /确认发布/ }));
  expect(await main.findByText('已发布')).toBeVisible();
  expect(publishAttempts).toHaveLength(1);
  expect(publishAttempts[0]).toMatchObject({ published: true });
  expect(publishAttempts[0]).not.toMatchObject({ confirm_warnings: true });
  expect(main.getByText(/企业受限令牌/)).toBeVisible();
  expect(main.getByText(/HTTP|SSE/)).toBeVisible();
  expect(main.getByText(/stdio/i)).toBeVisible();
  const auditHeading = await main.findByText('调用审计');
  expect(auditHeading).toBeVisible();
  expect(await main.findByRole('row', { name: /订单跟进.*成功|成功.*订单跟进/ })).toBeVisible();
  expect(main.getByRole('row', { name: /结算依据.*拒绝|拒绝.*结算依据/ })).toBeVisible();
  expect(main.queryByText(/原型|\bmock\b|开发中|版本\s*0\.0\.3/i)).not.toBeInTheDocument();
});
