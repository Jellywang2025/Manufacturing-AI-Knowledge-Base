import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

function startChat(handle: (path: string, options?: RequestInit) => Promise<Response>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, '');
    if (path === '/auth/me') return Response.json({
      user_id: 7, workspace_id: 19, is_fde_admin: false, username: '资料经办人',
      permissions: ['knowledge:read'],
    });
    if (path === '/workspaces') return Response.json([{ id: 19, code: 'forge', name: '锻造厂' }]);
    if (path === '/knowledge/spaces') return Response.json([{ id: 4, name: '采购' }, { id: 5, name: '售后' }]);
    return handle(path, options);
  }));
  sessionStorage.setItem('makb.session', 'space-lifecycle-session');
  render(<MemoryRouter initialEntries={['/knowledge/chat']}><App /></MemoryRouter>);
  return userEvent.setup();
}

test('切换知识空间清除旧回答，即使上一空间的提问在切换后才完成', async () => {
  let resolveResponse!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { resolveResponse = resolve; });
  let previousRequest: AbortSignal | null | undefined;
  const user = startChat(async (path, options) => {
    if (path === '/knowledge/spaces/4/questions/6') return Response.json({
      id: 6, question: '现有采购记录', answer: '采购文件中的内部信息', citations: [],
    });
    if (path === '/knowledge/spaces/4/questions') {
      if (options?.method === 'POST') {
        previousRequest = options.signal;
        return response;
      }
      return Response.json([{ id: 6, question: '现有采购记录' }]);
    }
    if (path === '/knowledge/spaces/5/questions') return Response.json([]);
    throw new Error(`未预期的请求 ${path}`);
  });
  const spaces = await screen.findByLabelText('知识空间');
  await user.selectOptions(spaces, '4');
  await user.click(await screen.findByRole('button', { name: '现有采购记录' }));
  expect(await screen.findByText('采购文件中的内部信息')).toBeVisible();
  await user.type(screen.getByLabelText('问题'), '是否还有采购记录？');
  await user.click(screen.getByRole('button', { name: '提问' }));
  expect(screen.queryByText('采购文件中的内部信息')).not.toBeInTheDocument();
  await user.selectOptions(spaces, '5');
  expect(previousRequest?.aborted).toBe(true);
  await act(() => resolveResponse(Response.json({
    id: 7, question: '是否还有采购记录？', answer: '上一空间延迟到达的正文', citations: [],
  })));
  expect(await screen.findByText('此空间暂无提问记录。')).toBeVisible();
  expect(screen.queryByText('上一空间延迟到达的正文')).not.toBeInTheDocument();
  expect(screen.getByLabelText('问题')).toHaveValue('');
});

test('引用两处展示同一更正值，翻页核验期间关闭需要重新读取回答', async () => {
  const questions = '/knowledge/spaces/4/questions';
  const question = { id: 6, question: '采购价是多少？' };
  const file = '机床合同.pdf';
  const citation = {
    id: 8, document_id: 46, filename: file, excerpt: '历史采购金额', page_no: 1, bbox: [0.1, 0.2, 0.3, 0.4],
    preview_url: '/api/v1/knowledge/documents/46/preview?page=1', corrected: false,
  };
  let revoked = false;
  let pageRequest: AbortSignal | null | undefined;
  let resolvePage!: (response: Response) => void;
  const pendingPage = new Promise<Response>((resolve) => { resolvePage = resolve; });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:permission-review'; }
    static revokeObjectURL() {}
  });
  const user = startChat(async (path, options) => {
    if (path === questions) return Response.json([question]);
    if (path === `${questions}/6`) return Response.json(revoked
      ? { ...question, answer: '原回答已受权限限制。', citations: [] }
      : { ...question, answer: '历史采购价为 33 万元。', citations: [citation] });
    if (path === `${questions}/6/citations/8`) return Response.json({
      ...citation, corrected: true, replacement: { id: 9, value: '290000' },
    });
    if (path === '/knowledge/documents/46/preview?page=1') return new Response(new Uint8Array([137, 80, 78, 71]), {
      headers: { 'Content-Type': 'image/png', 'X-Page-Count': '2' },
    });
    if (path === '/knowledge/documents/46/preview?page=2') {
      pageRequest = options?.signal;
      return pendingPage;
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  await user.selectOptions(await screen.findByLabelText('知识空间'), '4');
  await user.click(await screen.findByRole('button', { name: question.question }));
  await user.click(await screen.findByRole('button', { name: file }));
  const drawer = await screen.findByRole('dialog', { name: '引用证据' });
  expect(await within(drawer).findByText('已更正 · 当前值 290000')).toBeVisible();
  expect(await screen.findByRole('button', { name: /机床合同.pdf.*已更正.*290000/ })).toBeVisible();

  revoked = true;
  await user.click(within(drawer).getByRole('button', { name: '下一页' }));
  expect(pageRequest?.aborted).toBe(false);
  expect(screen.queryByText(/33 万元|290000|历史采购金额/)).not.toBeInTheDocument();
  expect(within(drawer).queryByRole('img')).not.toBeInTheDocument();
  await user.click(within(drawer).getByRole('button', { name: '关闭引用证据' }));
  expect(await screen.findByText('原回答已受权限限制。')).toBeVisible();
  expect(pageRequest?.aborted).toBe(true);
  await act(() => resolvePage(Response.json({ detail: '资料不存在或无权访问' }, { status: 404 })));
  expect(screen.queryByText(/33 万元|290000|历史采购金额/)).not.toBeInTheDocument();
});

test('历史列表收到空间拒绝后清除回答并取消在途的历史详情', async () => {
  const questions = '/knowledge/spaces/4/questions';
  const question = { id: 6, question: '已有订单？' };
  let revoked = false;
  let detailSignal: AbortSignal | null | undefined;
  let resolveDetail!: (response: Response) => void;
  const detail = new Promise<Response>((resolve) => { resolveDetail = resolve; });
  const record = { ...question, answer: '旧空间中的受限正文', citations: [] };
  const user = startChat(async (path, options) => {
    if (path === questions) return revoked
      ? Response.json({ detail: '无权访问知识空间' }, { status: 403 }) : Response.json([question]);
    if (path === `${questions}/6`) {
      if (!revoked) return Response.json(record);
      detailSignal = options?.signal;
      return detail;
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  await user.selectOptions(await screen.findByLabelText('知识空间'), '4');
  await user.click(await screen.findByRole('button', { name: question.question }));
  expect(await screen.findByText(record.answer)).toBeVisible();
  revoked = true;
  await act(async () => window.dispatchEvent(new Event('focus')));
  expect(await screen.findByText('无权访问知识空间')).toBeVisible();
  expect(detailSignal?.aborted).toBe(true);
  await act(() => resolveDetail(Response.json(record)));
  expect(screen.queryByText(record.answer)).not.toBeInTheDocument();
});
