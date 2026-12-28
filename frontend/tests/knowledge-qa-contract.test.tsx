import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const space = { id: 11, name: '生产设备交付' };
const filename = '设备交付合同.pdf';
const selectedAttachment = '准备移交的合同.pdf';
const retainedAttachment = '访谈留痕.pdf';
const question = '这份合同的总金额是多少？';
const questions = `/knowledge/spaces/${space.id}/questions`;
const oldQuestion = `${questions}/30`;
const oldCitation = `${oldQuestion}/citations/31`;
const preview = '/knowledge/documents/21/preview?page=2';
const transfer = '/fde/checklists/attachments/42/transfer';
const fixtureToken = 'qa-contract-session';

function startApp(isFde = false) {
  const state = { corrected: false, revoked: false };
  const citation = {
    id: 31, document_id: 21, filename, evidence_id: 22, page_no: 2,
    bbox: [0.1, 0.2, 0.5, 0.3], excerpt: '合同总金额：78万元', preview_url: `/api/v1${preview}`,
    can_download: false,
  };
  function currentCitation() {
    return { ...citation, corrected: state.corrected, replacement: state.corrected
      ? { id: 23, value: '180000', excerpt: '合同总金额：18万元' } : null };
  }
  function currentHistory() {
    return { id: 30, question, answer: state.revoked ? '原回答已受权限限制。' : '合同总金额为78万元。',
      citations: state.revoked ? [] : [currentCitation()] };
  }
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, '');
    const method = options?.method ?? 'GET';
    if (path === '/auth/me') return Response.json({
      user_id: 17, workspace_id: 27, is_fde_admin: isFde, username: isFde ? '实施工程师' : '合同经办人',
      permissions: ['knowledge:read', 'knowledge:download'], role_ids: [4], role_names: ['资料经办'],
      dept_id: 2, dept_descendants: [],
    });
    if (path === '/workspaces') return Response.json([{ id: 27, code: 'factory-a', name: '设备制造厂' }]);
    const headers = new Headers(options?.headers);
    expect(headers.get('Authorization')).toBe(`Bearer ${fixtureToken}`);
    expect(headers.get('X-Workspace-Id')).toBe('27');
    if (path === '/knowledge/spaces') return Response.json([space, { id: 12, name: '售后服务' }]);
    if (path.startsWith(`/knowledge/spaces/${space.id}/documents?`)) return Response.json([], { headers: { 'X-Total-Count': '0' } });
    // 拟定问答、历史、引用请求。这里提供确定的服务器回执供真实页面消费。
    if (path === `${questions}/stream` && method === 'POST') {
      expect(JSON.parse(String(options?.body))).toEqual({ question });
      return new Response(`event: done\ndata: ${JSON.stringify(currentHistory())}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } });
    }
    if (path === questions) return Response.json([{ id: 30, question }]);
    if (path === oldQuestion) return Response.json(currentHistory());
    if (path === oldCitation) return state.revoked
      ? Response.json({ detail: '资料不存在或无权访问' }, { status: 404 }) : Response.json(currentCitation());
    if (path === preview) return state.revoked
      ? Response.json({ detail: '资料不存在或无权访问' }, { status: 404 })
      : new Response(new Uint8Array([137, 80, 78, 71]), {
        headers: { 'Content-Type': 'image/png', 'X-Page-Count': '3', 'X-Page-Content-Box': '0,0,1,1' },
      });
    if (path === `/knowledge/spaces/${space.id}/grant-options`) return Response.json({
      users: [{ id: 18, username: '设备经办人' }], departments: [],
    });
    if (path === '/fde/archive') return Response.json({
      notes: [{ id: 1, item_title: '资料移交', content: '实施组内部访谈纪要', author_name: '实施工程师',
        created_by: 17, created_at: '2026-12-04T08:30:00Z', updated_at: null }],
      attachments: [selectedAttachment, retainedAttachment].map((name, index) => ({
        id: 42 + index, filename: name, item_title: '资料移交', size_bytes: 30,
        created_at: '2026-12-04T08:30:00Z', deletion_pending: false,
      })),
    });
    if (path === transfer && method === 'POST') return Response.json({ id: 45 }, { status: 201 });
    throw new Error(`未预期的请求 ${method} ${path}`);
  });
  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:qa-contract-page'; }
    static revokeObjectURL() { /* 测试内的固定预览地址没有真实资源。 */ }
  });
  sessionStorage.setItem('makb.session', fixtureToken);
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App /></MemoryRouter>);
  return { user: userEvent.setup(), fetch, state };
}

function expectBusinessCopy() {
  const main = screen.getByRole('main');
  expect(main).not.toHaveTextContent(/Spec-?0?2|\bMock\b|\bDemo\b|开发说明|示意|演示|原型版本|v?0\.0\.2/i);
  expect(screen.queryByRole('button', { name: /切换.*角色|角色.*切换|演示身份/ })).not.toBeInTheDocument();
  expect(screen.queryByRole('combobox', { name: /切换.*角色|角色.*切换|演示身份/ })).not.toBeInTheDocument();
}

test('AC-03/04/08 从工作台导航提问、复看更正引用并按当前权限清除旧内容', async () => {
  const { user, fetch, state } = startApp();
  await user.click(await screen.findByRole('link', { name: '统一智能对话助手' }));
  expect(await screen.findByRole('heading', { name: '知识空间问答', level: 1 })).toBeVisible();
  await user.selectOptions(await screen.findByLabelText('知识空间'), String(space.id));
  await user.type(await screen.findByRole('textbox', { name: /问题|提问/ }), question);
  await user.click(screen.getByRole('button', { name: '提问' }));
  expect(await screen.findByText('合同总金额为78万元。')).toBeVisible();
  expectBusinessCopy();
  expect(fetch.mock.calls.some(([path]) => String(path).includes('/spaces/12/questions'))).toBe(false);

  state.corrected = true;
  await user.click(screen.getByRole('link', { name: '企业资料库' }));
  await user.click(screen.getByRole('link', { name: '统一智能对话助手' }));
  await user.selectOptions(await screen.findByLabelText('知识空间'), String(space.id));
  await user.click(await screen.findByRole('button', { name: question }));
  expect(await screen.findByText('合同总金额为78万元。')).toBeVisible();
  const source = await screen.findByRole('button', { name: new RegExp(filename) });
  expect(source).toHaveTextContent('已更正');
  await user.click(source);
  const drawer = await screen.findByRole('dialog', { name: /引用|证据/ });
  expect(await within(drawer).findByText(/已更正/)).toBeVisible();
  expect(within(drawer).getByText(/18\s*万|180[,.]?000/)).toBeVisible();
  expect(within(drawer).getByText(/第\s*2\s*(?:\/\s*3\s*)?页/)).toBeVisible();
  expect(await within(drawer).findByLabelText('原文高亮')).toBeVisible();
  expect(within(drawer).queryByRole('button', { name: '下载原件' })).not.toBeInTheDocument();
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(`/api/v1${preview}`, expect.anything()));
  expect(fetch).toHaveBeenCalledWith(`/api/v1${oldCitation}`, expect.anything());

  state.revoked = true;
  await user.click(within(drawer).getByRole('button', { name: /关闭/ }));
  await user.click(screen.getByRole('button', { name: new RegExp(filename) }));
  expect(await screen.findByText('资料不存在或无权访问')).toBeVisible();
  expect(screen.queryByText('合同总金额为78万元。')).not.toBeInTheDocument();
  expect(screen.queryByText(/18\s*万|180[,.]?000/)).not.toBeInTheDocument();
  expect(screen.queryByRole('img', { name: new RegExp(filename) })).not.toBeInTheDocument();
  expectBusinessCopy();
});

test('AC-06 从内部过程档案只转存选中的附件并明确设置目标阅读权限', async () => {
  const { user, fetch } = startApp(true);
  await user.click(await screen.findByRole('link', { name: '内部过程档案' }));
  const selected = (await screen.findByText(selectedAttachment)).closest('li');
  expect(selected).not.toBeNull();
  expect(screen.getByText(retainedAttachment)).toBeVisible();
  await user.click(within(selected!).getByRole('button', { name: /转存.*企业.*空间/ }));
  const dialog = await screen.findByRole('dialog', { name: /转存.*企业.*空间/ });
  const fields = within(dialog);
  const submit = fields.getByRole('button', { name: /确认转存/ });
  await user.selectOptions(await fields.findByLabelText('目标知识空间'), String(space.id));
  await user.type(fields.getByLabelText('文件版本'), '正式签署版');
  await user.selectOptions(fields.getByLabelText('有效状态'), 'ACTIVE');
  await user.selectOptions(fields.getByLabelText('文件授权范围'), 'USER');
  expect(submit).toBeDisabled();
  await user.click(fields.getByRole('button', { name: '添加个人授权' }));
  await user.selectOptions(await fields.findByLabelText('添加人员'), '18');
  await user.click(submit);
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(`/api/v1${transfer}`, expect.objectContaining({ method: 'POST' })));
  const request = fetch.mock.calls.find(([path]) => String(path) === `/api/v1${transfer}`)?.[1];
  expect(JSON.parse(String(request?.body))).toMatchObject({
    space_id: space.id, scope_type: 'USER', user_grants: [{ user_id: 18, access: 'READ' }],
    version: '正式签署版', status: 'ACTIVE',
  });
  expect(fetch.mock.calls.filter(([path]) => String(path).endsWith('/transfer'))).toHaveLength(1);
  expect(screen.getByText(retainedAttachment)).toBeVisible();
  expect(screen.getByText('实施组内部访谈纪要')).toBeVisible();
  expectBusinessCopy();
});
