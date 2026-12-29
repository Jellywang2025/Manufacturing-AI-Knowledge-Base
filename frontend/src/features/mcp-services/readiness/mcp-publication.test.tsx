import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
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

const receiptA = { ref: 'ref-a', sales_order_no: 'S+&1', shipment_no: '同号-01' };
const receiptB = { ref: 'ref-b', sales_order_no: 'S+&2', shipment_no: '同号-01' };
const registered = { id: 75, title: '登记签收缺口 75', affected_scope: '签收', degradation_strategy: '先核对' };
const publisherPermissions = ['mcp:publish', 'system:audit:read'];
const factRead = 'analytics:overview:read';
const qualityPermissions = [factRead, 'ingestion:quality:read', 'ingestion:gap:read'];
type RepairTarget = { code: string; gap_ids: number[]; facts: (typeof receiptA | { ref: string; work_order_no: string })[] };

function NavigationAddress() {
  const { pathname, search } = useLocation();
  return <output aria-label="当前页面地址">{pathname + search}</output>;
}

function openPublication(status: Status, fixture: {
  target?: RepairTarget;
  permissions?: string[];
  isFdeAdmin?: boolean;
} = {}) {
  let published = false;
  let warning = firstWarning;
  let warningRevision = initialRevision;
  let repairAllowed = true;
  const publishAttempts: unknown[] = [];
  const isFdeAdmin = fixture.isFdeAdmin ?? true;
  const profile = {
    user_id: 9, username: isFdeAdmin ? '实施管理员' : '企业发布员',
    workspace_id: workspace.id, is_fde_admin: isFdeAdmin,
    data_scope: 'ALL', role_ids: isFdeAdmin ? [] : [13],
    permissions: [...publisherPermissions, ...(fixture.permissions ?? [])],
  };
  const servedProfiles: (typeof profile)[] = [];
  const servedRepairs: { repair_targets?: RepairTarget[]; gap_basis: (typeof registered)[] }[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const path = String(input).split('?')[0];
    const method = request?.method ?? 'GET';
    if (path === '/api/v1/auth/me') {
      servedProfiles.push(profile);
      return Response.json(profile);
    }
    if (path === '/api/v1/workspaces') return Response.json([workspace]);
    const headers = new Headers(request?.headers);
    expect(headers.get('X-Workspace-Id')).toBe(String(workspace.id));
    expect(headers.get('Authorization')).toBe('Bearer ui-test-session');
    if (path === readiness) {
      const targets = fixture.target && (repairAllowed ? [fixture.target] : []);
      const repairs = {
        repair_targets: targets,
        gap_basis: targets?.some(({ gap_ids }) => gap_ids.includes(registered.id)) ? [registered] : [],
      };
      servedRepairs.push(repairs);
      return Response.json({
        status, published, enabled: published,
        blockers: status === 'red' ? [{ code: 'unconfirmed_ruling', message: '交付数量口径尚未确认' }] : [],
        warnings: status === 'yellow' ? [warning] : [],
        warning_revision: status === 'yellow' ? warningRevision : null,
        ...repairs,
        tools: [{ name: 'query_orders', label: '订单跟进', status }],
      });
    }
    if (path === publication && method === 'PUT') {
      const payload = JSON.parse(String(request?.body));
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
    if (path === '/api/v1/ingestion/data-gaps') return Response.json([]);
    if (path === '/api/v1/ingestion/quality/checks/latest') return Response.json(null);
    throw new Error(`未预期的工作台请求 ${method} ${path}`);
  }));
  sessionStorage.setItem('makb.session', 'ui-test-session');
  render(<MemoryRouter initialEntries={['/services/mcp']}><App /><NavigationAddress /></MemoryRouter>);
  return {
    publishAttempts,
    servedRepairs,
    expectPublisher(permissions: string[]) {
      expect(servedProfiles).toEqual([expect.objectContaining({
        workspace_id: workspace.id, is_fde_admin: false, role_ids: [13],
        permissions: [...publisherPermissions, ...permissions],
      })]);
    },
    user: userEvent.setup(),
    revokeTargets() { repairAllowed = false; },
    reviseWarning() {
      warning = revisedWarning;
      warningRevision = revisedRevision;
    },
  };
}

test('AC-02 红灯口径与黄灯缺口指向不同的受权修复入口', async () => {
  openPublication('red');
  expect(await (await publicationPage()).findByRole('link', { name: '去修复' }))
    .toHaveAttribute('href', '/data/metrics?workspace=31');
});

test.each([
  { title: '仅登记', ids: [registered.id], facts: [], chosen: /去修复.*登记签收缺口 75/, location: { gapId: '75' } },
  { title: '仅事实', ids: [], facts: [receiptA], chosen: /去修复.*S\+&1.*同号-01/, location: { repairRef: 'ref-a' } },
  { title: '共存且出库同号', ids: [registered.id], facts: [receiptA, receiptB],
    chosen: /去修复.*S\+&2.*同号-01/, location: { repairRef: 'ref-b' } },
])('AC-02 黄灯发出当前授权空间和完整定位参数 $title', async ({ ids, facts, chosen, location }) => {
  const expected = { code: firstWarning.code, gap_ids: ids, facts };
  const { user, expectPublisher, servedRepairs } = openPublication('yellow', {
    target: expected, permissions: qualityPermissions, isFdeAdmin: false,
  });
  const main = await publicationPage();
  expect(await main.findByText(gap)).toBeVisible();
  expectPublisher(qualityPermissions);
  expect(servedRepairs).toEqual([{ repair_targets: [expected], gap_basis: ids.length ? [registered] : [] }]);
  const link = await main.findByRole('link', { name: chosen });
  expect(main.getAllByRole('link', { name: /去修复/ })).toHaveLength(ids.length + facts.length);
  await user.click(link);
  const target = new URL(screen.getByLabelText('当前页面地址').textContent!, 'http://localhost');
  expect(target.pathname).toBe('/data/quality');
  expect([...target.searchParams.entries()].sort()).toEqual(Object.entries({
    section: 'gaps', gapStatus: 'open', workspace: '31', repairCode: firstWarning.code, ...location,
  }).sort());
});

test('AC-02 撤权复检后保留告警并移除旧的链接', async () => {
  const expected = { code: firstWarning.code, gap_ids: [], facts: [receiptA] };
  const { user, revokeTargets, expectPublisher, servedRepairs } = openPublication('yellow', {
    target: expected, permissions: qualityPermissions, isFdeAdmin: false,
  });
  const main = await publicationPage();
  expect(await main.findByText(gap)).toBeVisible();
  expectPublisher(qualityPermissions);
  expect(servedRepairs).toEqual([{ repair_targets: [expected], gap_basis: [] }]);
  expect(await main.findByRole('link', { name: /去修复.*S\+&1.*同号-01/ })).toBeVisible();
  revokeTargets();
  await user.click(main.getByRole('button', { name: '重新检查' }));
  await waitFor(() => expect(servedRepairs).toEqual([
    { repair_targets: [expected], gap_basis: [] },
    { repair_targets: [], gap_basis: [] },
  ]));
  expect(await main.findByText(gap)).toBeVisible();
  expect(main.queryByRole('link', { name: /去修复/ })).not.toBeInTheDocument();
});

test('AC-02 事实有读权但无目标页权限时没有黄灯修复入口', async () => {
  const expected = { code: firstWarning.code, gap_ids: [], facts: [receiptA] };
  const { expectPublisher, servedRepairs } = openPublication('yellow', {
    target: expected, permissions: [factRead], isFdeAdmin: false,
  });
  const main = await publicationPage();
  expect(await main.findByText(gap)).toBeVisible();
  expectPublisher([factRead]);
  expect(servedRepairs).toEqual([{ repair_targets: [expected], gap_basis: [] }]);
  expect(screen.getByLabelText('当前页面地址')).toHaveTextContent('/services/mcp');
  expect(main.queryByRole('link', { name: /去修复/ })).not.toBeInTheDocument();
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
