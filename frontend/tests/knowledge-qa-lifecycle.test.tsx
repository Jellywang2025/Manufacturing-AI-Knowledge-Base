import { act, render, screen, waitFor, within } from '@testing-library/react';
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
    if (path === '/knowledge/spaces/4/questions/stream' && options?.method === 'POST') {
      previousRequest = options.signal;
      return response;
    }
    if (path === '/knowledge/spaces/4/questions') {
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
  await act(() => resolveResponse(new Response(`event: done\ndata: ${JSON.stringify({
    id: 7, question: '是否还有采购记录？', answer: '上一空间延迟到达的正文', citations: [],
  })}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } })));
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
  const otherCitation = { ...citation, id: 10, document_id: 47, filename: '采购谈判记录.pdf' };
  let revoked = false;
  let otherSourceRevoked = false;
  let pageRequest: AbortSignal | null | undefined;
  let resolvePage!: (response: Response) => void;
  const pendingPage = new Promise<Response>((resolve) => { resolvePage = resolve; });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:permission-review'; }
    static revokeObjectURL() {}
  });
  const user = startChat(async (path, options) => {
    if (path === questions) return Response.json([question]);
    if (path === `${questions}/6`) {
      if (revoked) return Response.json({ ...question, answer: '原回答已受权限限制。', citations: [] });
      if (otherSourceRevoked) return Response.json({ ...question, answer: '部分引用已受权限限制。', citations: [citation] });
      return Response.json({ ...question, answer: '历史采购价为 33 万元。', citations: [citation, otherCitation] });
    }
    if (path === `${questions}/6/citations/8`) return Response.json({
      ...citation, corrected: true, replacement: { id: 9, value: '290000' },
    });
    if (path === '/knowledge/documents/46/preview?page=2' && revoked) {
      pageRequest = options?.signal;
      return pendingPage;
    }
    if (path === '/knowledge/documents/46/preview?page=2') otherSourceRevoked = true;
    if (path.startsWith('/knowledge/documents/46/preview?page=')) {
      return new Response(new Uint8Array([137, 80, 78, 71]), {
        headers: { 'Content-Type': 'image/png', 'X-Page-Count': '2' },
      });
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  await user.selectOptions(await screen.findByLabelText('知识空间'), '4');
  await user.click(await screen.findByRole('button', { name: question.question }));
  await user.click(await screen.findByRole('button', { name: file }));
  const drawer = await screen.findByRole('dialog', { name: '引用证据' });
  expect(await within(drawer).findByText('已更正 · 当前值 290000')).toBeVisible();
  expect(await screen.findByRole('button', { name: /机床合同.pdf.*已更正.*290000/ })).toBeVisible();
  expect(screen.getByRole('button', { name: '采购谈判记录.pdf' })).toBeVisible();
  await user.click(within(drawer).getByRole('button', { name: '下一页' }));
  expect(await screen.findByText('部分引用已受权限限制。')).toBeVisible();
  expect(screen.queryByRole('button', { name: '采购谈判记录.pdf' })).not.toBeInTheDocument();
  expect(screen.queryByText('历史采购价为 33 万元。')).not.toBeInTheDocument();
  await user.click(within(drawer).getByRole('button', { name: '上一页' }));
  expect(await within(drawer).findByText('已更正 · 当前值 290000')).toBeVisible();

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

test('再次校准后从原引用打开最新更正依据和原页位置', async () => {
  const questions = '/knowledge/spaces/4/questions';
  const question = { id: 9, question: '采购款如何校准？' };
  const filename = '检测设备合同.pdf';
  const intermediate = { id: 61, value: '310000', label: '采购款',
    evidence: [{ page_no: 1, bbox: [0.15, 0.2, 0.45, 0.35], text: '上一版采购款' }] };
  const current = { id: 62, value: '250000', label: '采购款',
    evidence: [{ page_no: 2, bbox: [0.3, 0.33, 0.76, 0.45], text: '最新核准采购款' }] };
  let recalibrated = false;
  const quote = () => ({
    id: 8, document_id: 46, filename, excerpt: '历史采购款', page_no: 1, bbox: [0.1, 0.2, 0.3, 0.4],
    preview_url: '/api/v1/knowledge/documents/46/preview?page=1', corrected: true,
    replacement: recalibrated ? { id: current.id, value: current.value } : { id: intermediate.id, value: intermediate.value },
  });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:calibrated-origin'; }
    static revokeObjectURL() {}
  });
  const user = startChat(async (path) => {
    if (path === questions) return Response.json([question]);
    if (path === `${questions}/9`) return Response.json({ ...question, answer: '当时列示采购款 40 万元。', citations: [quote()] });
    if (path === `${questions}/9/citations/8`) return Response.json(quote());
    if (path === '/knowledge/documents/46/formal-evidence/61') {
      return Response.json({ ...intermediate, corrected: true, replacement: current });
    }
    if (path === '/knowledge/documents/46/formal-evidence/62') return Response.json({ ...current, corrected: false });
    if (path.startsWith('/knowledge/documents/46/preview?page=')) {
      return new Response(new Uint8Array([137, 80, 78, 71]), {
        headers: { 'Content-Type': 'image/png', 'X-Page-Count': '2' },
      });
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  await user.selectOptions(await screen.findByLabelText('知识空间'), '4');
  await user.click(await screen.findByRole('button', { name: question.question }));
  await user.click(await screen.findByRole('button', { name: new RegExp(filename) }));
  const drawer = await screen.findByRole('dialog', { name: '引用证据' });
  expect(await within(drawer).findByText('已更正 · 当前值 310000')).toBeVisible();
  recalibrated = true;
  await user.click(within(drawer).getByRole('button', { name: '查看更正依据' }));
  expect(await within(drawer).findByText('已更正 · 当前值 250000')).toBeVisible();
  expect(await within(drawer).findByLabelText('原文高亮')).toHaveStyle({ left: '30%', top: '33%' });
  expect(await within(drawer).findByRole('img', { name: /第 2 页/ })).toBeVisible();
  expect(screen.queryByText(/310000/)).not.toBeInTheDocument();
});

test.each([
  { name: '更正依据退回待核后恢复可读历史', withdrawn: true, switchHistory: false, notice: '当前无有效取材依据。' },
  { name: '更正依据没有原文位置时恢复可读历史', withdrawn: false, switchHistory: false, notice: '当前依据暂无原文位置。' },
  { name: '待核确认在途时切换历史以取消旧请求', withdrawn: true, switchHistory: true, notice: '当前无有效取材依据。' },
])('$name', async ({ withdrawn, switchHistory, notice }) => {
  const questions = '/knowledge/spaces/4/questions';
  const historyPath = `${questions}/9`;
  const citationPath = `${historyPath}/citations/8`;
  const evidencePath = '/knowledge/documents/46/formal-evidence/61';
  const previewPath = '/knowledge/documents/46/preview?page=1';
  const question = { id: 9, question: '采购款原来是多少？' };
  const otherQuestion = { id: 10, question: '售后安排是什么？' };
  const file = '检测设备合同.pdf';
  const former = { id: 61, value: '310000', label: '采购款', evidence: [] };
  const quote = (replacement: typeof former | null) => ({
    id: 8, document_id: 46, filename: file, excerpt: '历史采购款', page_no: 1, bbox: [0.1, 0.2, 0.3, 0.4],
    preview_url: `/api/v1${previewPath}`, corrected: true, replacement,
  });
  const other = { ...quote(null), id: 10, document_id: 47, filename: '采购谈判记录.pdf' };
  let changed = false;
  let historySignal: AbortSignal | null | undefined;
  let resolveHistory!: (response: Response) => void;
  const pendingHistory = new Promise<Response>((resolve) => { resolveHistory = resolve; });
  const requests: string[] = [];
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:pending-calibration'; }
    static revokeObjectURL() {}
  });
  const user = startChat(async (path, options) => {
    requests.push(path);
    if (path === questions) return Response.json([question, otherQuestion]);
    if (path === `${questions}/10`) return Response.json({ ...otherQuestion, answer: '售后已有专人接手。', citations: [] });
    if (path === historyPath) {
      if (changed) {
        historySignal = options?.signal;
        return pendingHistory;
      }
      return Response.json({ ...question, answer: '当时列示采购款 40 万元和谈判折扣。', citations: [quote(former), other] });
    }
    if (path === citationPath) return Response.json(quote(changed && withdrawn ? null : former));
    if (path === evidencePath) return Response.json({ ...former, corrected: withdrawn, replacement: null });
    if (path === previewPath) {
      return new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'Content-Type': 'image/png' } });
    }
    throw new Error(`未预期的请求 ${path}`);
  });

  await user.selectOptions(await screen.findByLabelText('知识空间'), '4');
  await user.click(await screen.findByRole('button', { name: question.question }));
  await user.click(await screen.findByRole('button', { name: /检测设备合同\.pdf/ }));
  const drawer = await screen.findByRole('dialog', { name: '引用证据' });
  expect(await within(drawer).findByText('已更正 · 当前值 310000')).toBeVisible();
  expect(screen.getByRole('button', { name: /采购谈判记录\.pdf/ })).toBeVisible();

  requests.length = 0;
  changed = true;
  await user.click(within(drawer).getByRole('button', { name: '查看更正依据' }));
  expect(await within(drawer).findByText(notice)).toBeVisible();
  expect(screen.queryByText(/谈判折扣|310000/)).not.toBeInTheDocument();
  expect(within(drawer).queryByRole('img')).not.toBeInTheDocument();
  await waitFor(() => expect(requests).toEqual([evidencePath, historyPath]));
  if (switchHistory) {
    await user.click(screen.getByRole('button', { name: otherQuestion.question }));
    expect(await screen.findByText('售后已有专人接手。')).toBeVisible();
    expect(historySignal?.aborted).toBe(true);
  }
  await act(() => resolveHistory(Response.json({
    ...question, answer: '当时列示采购款 40 万元。', citations: [quote(withdrawn ? null : former)],
  })));
  if (switchHistory) {
    expect(drawer).not.toBeInTheDocument();
    expect(screen.queryByText('当时列示采购款 40 万元。')).not.toBeInTheDocument();
    expect(requests).toEqual([evidencePath, historyPath, `${questions}/10`]);
    return;
  }

  expect(await screen.findByText('当时列示采购款 40 万元。')).toBeVisible();
  expect(drawer).toBeVisible();
  expect(within(drawer).getByText(notice)).toBeVisible();
  expect(screen.queryByRole('button', { name: /采购谈判记录\.pdf/ })).not.toBeInTheDocument();
  expect(requests).toEqual([evidencePath, historyPath, citationPath]);
});
