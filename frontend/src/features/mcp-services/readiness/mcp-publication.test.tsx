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
const firstWarning = { code: 'missing_receipt_date', message: gap, limitation: restriction };
const revisedWarning = {
  ...firstWarning,
  message: '出库单 AC05-SH-1 和 AC05-SH-2 缺签收日期',
  limitation: '仅统计已复核签收回单，未复核出库暂不计入',
};
const initialRevision = 'a'.repeat(64);
const revisedRevision = 'b'.repeat(64);
const conflict = '请确认当前数据缺口及调用限制后发布';
type Status = 'red' | 'yellow' | 'green';

function openPublication(status: Status) {
  let published = false;
  let warning = firstWarning;
  let warningRevision = initialRevision;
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
      status, published, enabled: published,
      blockers: status === 'red' ? [{ code: 'unconfirmed_ruling', message: '交付数量口径尚未确认' }] : [],
      warnings: status === 'yellow' ? [warning] : [],
      warning_revision: status === 'yellow' ? warningRevision : null,
      tools: [{ name: 'query_orders', label: '订单跟进', status }],
    });
    if (path === publication && method === 'PUT') {
      const payload = JSON.parse(String(options?.body));
      publishAttempts.push(payload);
      if (status === 'red' || (status === 'yellow' && (
        payload.confirm_warnings !== true || payload.warning_revision !== warningRevision
      ))) {
        return Response.json({ detail: conflict }, { status: 409 });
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
  return {
    publishAttempts,
    user: userEvent.setup(),
    reviseWarning() {
      warning = revisedWarning;
      warningRevision = revisedRevision;
    },
  };
}

test('AC-02 红灯口径与黄灯缺口指向不同的受权修复入口', async () => {
  openPublication('red');
  expect(await (await publicationPage()).findByRole('link', { name: '去修复' }))
    .toHaveAttribute('href', '/data/metrics');
});

test('AC-02 黄灯打开当前空间的未关闭缺口台账', async () => {
  openPublication('yellow');
  expect(await (await publicationPage()).findByRole('link', { name: '去修复' }))
    .toHaveAttribute('href', '/data/quality?section=gaps&gapStatus=open&workspace=31');
});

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
  expect(publishAttempts).toEqual([{ published: true, confirm_warnings: true, warning_revision: initialRevision }]);
  expect(await main.findByText('已发布')).toBeVisible();
});

test('AC-05 黄灯确认过期后展示最新告警，须再次手动确认且不自动重发', async () => {
  const { publishAttempts, reviseWarning, user } = openPublication('yellow');
  const main = await publicationPage();
  const publishButton = /^(申请)?发布(企业 MCP)?$/;
  expect(await main.findByText(gap)).toBeVisible();
  await user.click(main.getByRole('button', { name: publishButton }));
  const previousDialog = within(await screen.findByRole('dialog'));
  expect(previousDialog.getByText(restriction)).toBeVisible();

  reviseWarning();
  await user.click(previousDialog.getByRole('button', { name: /确认发布/ }));
  const firstAttempt = { published: true, confirm_warnings: true, warning_revision: initialRevision };
  expect(publishAttempts).toEqual([firstAttempt]);
  expect(await main.findByText(revisedWarning.message)).toBeVisible();
  expect(main.queryByText('已发布')).not.toBeInTheDocument();
  expect(screen.getByRole('main')).not.toHaveTextContent(revisedRevision);
  expect(publishAttempts).toEqual([firstAttempt]);

  if (!screen.queryByRole('dialog')) await user.click(main.getByRole('button', { name: publishButton }));
  const currentDialog = within(await screen.findByRole('dialog'));
  expect(currentDialog.getByText(revisedWarning.limitation)).toBeVisible();
  expect(currentDialog.queryByText(restriction)).not.toBeInTheDocument();
  expect(publishAttempts).toEqual([firstAttempt]);
  await user.click(currentDialog.getByRole('button', { name: /确认发布/ }));
  expect(await main.findByText('已发布')).toBeVisible();
  expect(publishAttempts).toEqual([firstAttempt, { ...firstAttempt, warning_revision: revisedRevision }]);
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
  expect(publishAttempts[0]).not.toHaveProperty('warning_revision');
  expect(main.getByText(/企业受限令牌/)).toBeVisible();
  expect(main.getByText(/HTTP|SSE/)).toBeVisible();
  expect(main.getByText(/stdio/i)).toBeVisible();
  const auditHeading = await main.findByText('调用审计');
  expect(auditHeading).toBeVisible();
  expect(await main.findByRole('row', { name: /订单跟进.*成功|成功.*订单跟进/ })).toBeVisible();
  expect(main.getByRole('row', { name: /结算依据.*拒绝|拒绝.*结算依据/ })).toBeVisible();
  expect(main.queryByText(/原型|\bmock\b|开发中|版本\s*0\.0\.3/i)).not.toBeInTheDocument();
});
