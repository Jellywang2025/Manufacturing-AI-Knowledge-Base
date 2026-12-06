import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../../../app/App';

// AC-06。新增网页地址、HTTP 路径、字段及状态值为拟定绑定。
const governanceWeb = '/services/mcp/fde';
const governanceApi = '/api/v1/services/mcp/fde';
const workspace = { id: 23, code: 'contract-plant', name: '合成合同工厂' };
const governanceEntry = /治理令牌|待确认草案|MCP 治理/;
const draftTitle = '调整合成合同阅读范围';
const readingScope = '仅允许合同财务经办人阅读';
const issuedSecret = 'governance-contract-one-time-value';
const tokenName = '合成厂治理任务';
const draftReviewUrl = `${governanceWeb}?draft=81`;
const governanceControls = /签发治理令牌|确认生效|驳回/;
type Decision = 'confirm' | 'reject';

function openWorkbench(admin: boolean, entry: string) {
  let status = 'PENDING';
  let tokenState = 'unused';
  const decisions: Decision[] = [];
  const tokenWrites: string[] = [];
  const governanceRequests: string[] = [];
  const draftDetail = () => ({
    id: 81, kind: 'acl', title: draftTitle, summary: readingScope,
    status, review_url: draftReviewUrl,
    arguments: { document_id: 197, scope_type: 'USER', user_grants: [{ user_id: 42, access: 'READ' }] },
  });
  const tokenDetail = () => ({
    id: 73, name: tokenName, token_mask: '****alue',
    expires_at: '2026-12-06T08:30:00Z', revoked_at: tokenState === 'revoked' ? '2026-12-06T08:15:00Z' : null,
  });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).split('?')[0];
    const method = options?.method ?? 'GET';
    if (path === '/api/v1/auth/me') return Response.json({
      user_id: admin ? 7 : 8, username: admin ? '实施管理员' : '企业发布负责人',
      workspace_id: workspace.id, is_fde_admin: admin, role_ids: [], data_scope: 'ALL',
      permissions: ['mcp:publish', 'system:audit:read'],
    });
    if (path === '/api/v1/workspaces') return Response.json([workspace]);
    if (path === '/api/v1/services/mcp/readiness') return Response.json({
      status: 'green', published: false, blockers: [], warnings: [], warning_revision: null, tools: [],
    });
    if (path.startsWith('/api/v1/system/') && method === 'GET') return Response.json([]);
    if (!path.startsWith(`${governanceApi}/`)) throw new Error(`未预期的工作台请求 ${method} ${path}`);
    governanceRequests.push(`${method} ${path}`);
    const headers = new Headers(options?.headers);
    expect(headers.get('X-Workspace-Id')).toBe(String(workspace.id));
    expect(headers.get('Authorization')).toBe('Bearer governance-contract-web-session');
    if (!admin) return Response.json({ detail: '仅实施管理员可查看' }, { status: 403 });
    if (path === `${governanceApi}/drafts` && method === 'GET') {
      return Response.json(status === 'PENDING' ? [draftDetail()] : []);
    }
    if (path === `${governanceApi}/drafts/81` && method === 'GET') return Response.json(draftDetail());
    for (const decision of ['confirm', 'reject'] as const) {
      if (path === `${governanceApi}/drafts/81/${decision}` && method === 'POST') {
        decisions.push(decision);
        status = decision === 'confirm' ? 'CONFIRMED' : 'REJECTED';
        return Response.json(draftDetail());
      }
    }
    if (path === `${governanceApi}/tokens` && method === 'GET') {
      return Response.json(tokenState === 'unused' ? [] : [tokenDetail()]);
    }
    if (path === `${governanceApi}/tokens` && method === 'POST') {
      tokenWrites.push('issue');
      expect(JSON.parse(String(options?.body))).toMatchObject({ name: tokenName });
      tokenState = 'issued';
      return Response.json({ ...tokenDetail(), plain_token: issuedSecret }, { status: 201 });
    }
    if (path === `${governanceApi}/tokens/73/revoke` && method === 'POST') {
      tokenWrites.push('revoke');
      tokenState = 'revoked';
      return new Response(null, { status: 204 });
    }
    throw new Error(`未预期的治理请求 ${method} ${path}`);
  }));
  sessionStorage.setItem('makb.session', 'governance-contract-web-session');
  render(<MemoryRouter initialEntries={[entry]}><App /></MemoryRouter>);
  return { decisions, governanceRequests, tokenWrites, user: userEvent.setup() };
}

test('AC-06 企业发布负责人可以看企业发布页面，直达链接也看不到实施草案和操作', async () => {
  const { governanceRequests, decisions, user } = openWorkbench(false, draftReviewUrl);
  const navigation = await screen.findByRole('navigation', { name: '工作台导航' });
  expect(screen.getByRole('main')).not.toHaveTextContent(draftTitle);
  expect(within(navigation).queryByRole('link', { name: governanceEntry })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: governanceControls })).not.toBeInTheDocument();
  await user.click(within(navigation).getByRole('link', { name: 'MCP 服务发布' }));
  expect(await screen.findByRole('heading', { name: 'MCP 服务发布' })).toBeVisible();
  expect(screen.getByRole('main')).not.toHaveTextContent(draftTitle);
  expect(screen.queryByRole('button', { name: governanceControls })).not.toBeInTheDocument();
  expect(decisions).toEqual([]);
  expect(governanceRequests.every((request) => request.startsWith('GET '))).toBe(true);
});

test.each([
  ['confirm', /确认生效/, /已确认|已生效/],
  ['reject', /驳回/, /已驳回/],
] as const)('AC-06 实施超管从返回的确认入口审阅真实变更，再手工提交 %s', async (decision, buttonName, outcome) => {
  const { decisions, user } = openWorkbench(true, draftReviewUrl);
  await screen.findByRole('navigation', { name: '工作台导航' });
  const main = within(screen.getByRole('main'));
  expect(await main.findByText(draftTitle, { exact: false })).toBeVisible();
  expect(main.getByText(readingScope, { exact: false })).toBeVisible();
  expect(decisions).toEqual([]);
  await user.click(main.getByRole('button', { name: buttonName }));
  const followUp = screen.queryByRole('dialog');
  if (followUp) await user.click(within(followUp).getByRole('button', { name: buttonName }));
  expect(await screen.findByText(outcome)).toBeVisible();
  expect(decisions).toEqual([decision]);
  expect(main.queryByRole('button', { name: /确认生效|驳回/ })).not.toBeInTheDocument();
  expect(screen.getByRole('main')).not.toHaveTextContent(/\bmock\b|开发中|版本\s*0\.0\.3/i);
});

test('AC-06 超管从正式工作台签发治理令牌并一键吊销，列表不显示明文', async () => {
  const { tokenWrites, user } = openWorkbench(true, '/services/mcp');
  await screen.findByRole('heading', { name: 'MCP 服务发布' });
  const entry = screen.queryByRole('link', { name: governanceEntry })
    ?? screen.queryByRole('button', { name: governanceEntry });
  if (entry) await user.click(entry);
  await user.click(await screen.findByRole('button', { name: /签发.{0,6}令牌/ }));
  await user.type(await screen.findByRole('textbox', { name: /令牌名称|名称/ }), tokenName);
  await user.click(screen.getByRole('button', { name: /确认签发|^签发$/ }));
  expect(await screen.findByText(issuedSecret, { exact: false })).toBeVisible();
  const dismissal = screen.queryByRole('button', { name: /关闭|完成|已复制|我已保存/ });
  if (dismissal) await user.click(dismissal);
  const row = await screen.findByRole('row', { name: new RegExp(tokenName) });
  expect(row).not.toHaveTextContent(issuedSecret);
  await user.click(within(row).getByRole('button', { name: /吊销/ }));
  const confirmation = screen.queryByRole('dialog');
  if (confirmation) await user.click(within(confirmation).getByRole('button', { name: /吊销/ }));
  expect(await screen.findByText(/已吊销/)).toBeVisible();
  expect(tokenWrites).toEqual(['issue', 'revoke']);
});
