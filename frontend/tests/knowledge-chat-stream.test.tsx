import { act, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import { KnowledgeChat } from '../src/features/knowledge/chat/KnowledgeChat';
import { createQuestionStream } from '../src/features/knowledge/chat/question-stream';
import { createLibraryTransfer } from '../src/features/knowledge/library/api';
import { createApi } from '../src/lib/api';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';

test('助手在最终回复前显示流式增量，并依照当前记录追问，拒答没有引用', async () => {
  const path = '/api/v1/knowledge/spaces/8/questions';
  const encoder = new TextEncoder();
  const requests: unknown[] = [];
  let finish!: (answer: object) => void;
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = String(input);
    if (url === '/api/v1/auth/me') return Response.json({
      id: 4, user_id: 4, username: '资料经办', workspace_id: 2, is_fde_admin: false, permissions: ['knowledge:read'],
    });
    if (url === '/api/v1/workspaces') return Response.json([{ id: 2, name: '合成工厂' }]);
    if (url === '/api/v1/knowledge/spaces') return Response.json([{ id: 8, name: '制度' }]);
    if (url === path && options?.method === 'GET') return Response.json([]);
    if (url === `${path}/stream` && options?.method === 'POST') {
      expect(new Headers(options.headers).get('X-Workspace-Id')).toBe('2');
      requests.push(JSON.parse(String(options.body)));
      return new Response(new ReadableStream({ start(controller) {
        if (requests.length === 1) {
          const delta = encoder.encode('event: delta\r\ndata: {"text":"首段正文。"}\r\n\r\n');
          controller.enqueue(delta.slice(0, 25));
          controller.enqueue(delta.slice(25));
        }
        finish = (answer) => {
          controller.enqueue(encoder.encode(`event: done\ndata: ${JSON.stringify(answer)}\n\n`));
          controller.close();
        };
        if (requests.length === 2) finish({ id: 21, question: '需要配备哪种设备？', answer: '可查资料没有覆盖这个问题。', citations: [] });
      } }), { headers: { 'Content-Type': 'text/event-stream' } });
    }
    throw new Error(`未预期的问答请求 ${url}`);
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'chat-stream-test');
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/knowledge/chat']}><App /></MemoryRouter>);
  await screen.findByRole('option', { name: '制度' });
  await user.selectOptions(screen.getByLabelText('知识空间'), '8');
  await user.type(await screen.findByLabelText('问题'), '巡检周期是什么？');
  await user.click(screen.getByRole('button', { name: '提问' }));
  expect(await screen.findByText('首段正文')).toBeVisible();
  expect(screen.queryByText('正式回答')).not.toBeInTheDocument();
  await act(() => finish({ id: 20, question: '巡检周期是什么？', answer: '正式回答', citations: [] }));
  expect(await screen.findByText('正式回答')).toBeVisible();
  await user.type(screen.getByLabelText('问题'), '需要配备哪种设备？');
  await user.click(screen.getByRole('button', { name: '提问' }));
  expect(await screen.findByText('可查资料没有覆盖这个问题。')).toBeVisible();
  expect(requests).toEqual([{ question: '巡检周期是什么？' }, { question: '需要配备哪种设备？', parent_question_id: 20 }]);
  expect(screen.queryByRole('list', { name: '回答引用' })).not.toBeInTheDocument();
});

const streamPath = '/api/v1/knowledge/spaces/8/questions/stream';
const draft = '巡检周期是什么？';
const combinedGraphemes = ['👩🏽‍🔧', 'e\u0301', '巡', '检'];
const encoder = new TextEncoder();

function sseEvent(type: 'delta' | 'done' | 'error', value: object) {
  return `event: ${type}\ndata: ${JSON.stringify(value)}\n\n`;
}

function streamResponse(body: BodyInit) {
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
}

function done(answer: string) {
  return sseEvent('done', { id: 20, question: draft, answer, citations: [] });
}

async function openStream(response: (path: string, options: RequestInit) => Response | Promise<Response>,
  canReadHistory = () => true) {
  const fetch = vi.fn(async (input: RequestInfo | URL, options: RequestInit) => {
    const path = String(input);
    if (path === '/api/v1/knowledge/spaces') return Response.json([{ id: 8, name: '制度' }, { id: 9, name: '设备' }]);
    if (path === '/api/v1/knowledge/spaces/8/questions') {
      return canReadHistory() ? Response.json([{ id: 7, question: '旧问答' }])
        : Response.json({ detail: '此空间已撤权' }, { status: 403 });
    }
    if (path === '/api/v1/knowledge/spaces/9/questions') return Response.json([]);
    return response(path, options);
  });
  vi.stubGlobal('fetch', fetch);
  const chat = render(<WorkbenchTheme><KnowledgeChat api={createApi('fixture', 2)}
    transfer={createLibraryTransfer('fixture', 2, () => {})}
    stream={createQuestionStream('fixture', 2, () => {})} hasWorkspace canRead /></WorkbenchTheme>);
  await screen.findByRole('option', { name: '制度' });
  fireEvent.change(screen.getByLabelText('知识空间'), { target: { value: '8' } });
  await screen.findByRole('button', { name: '旧问答' });
  fireEvent.change(screen.getByLabelText('问题'), { target: { value: draft } });
  return chat;
}

function displayFrames() {
  const scheduled = new Map<number, FrameRequestCallback>();
  let nextId = 0;
  const request = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
    scheduled.set(++nextId, callback);
    return nextId;
  });
  const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => { scheduled.delete(id); });
  return {
    async next() {
      await act(async () => {
        const frames = [...scheduled.values()];
        scheduled.clear();
        frames.forEach((callback) => callback(performance.now()));
      });
    },
    restore() { request.mockRestore(); cancel.mockRestore(); },
  };
}

async function sendQuestion() {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '提问' })); });
}

test('同一读取块的真实增量按完整字形跨帧递增，正式答复只取终帧', async () => {
  const cancel = vi.fn();
  await openStream((path) => {
    expect(path).toBe(streamPath);
    return streamResponse(new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode(sseEvent('delta', { text: combinedGraphemes.join('') }) + done('正式七天')));
      }, cancel,
    }));
  });
  const frames = displayFrames();
  try {
    await sendQuestion();
    expect(screen.queryByText('正式七天')).not.toBeInTheDocument();
    expect(cancel).toHaveBeenCalledOnce();
    for (const [index, grapheme] of combinedGraphemes.entries()) {
      await frames.next();
      expect(screen.getByText(combinedGraphemes.slice(0, index).join('') + grapheme)).toBeVisible();
      expect(screen.queryByText('正式七天')).not.toBeInTheDocument();
    }
    await frames.next();
    expect(screen.getByText('正式七天')).toBeVisible();
    expect(screen.queryByText(combinedGraphemes.join(''))).not.toBeInTheDocument();
  } finally {
    frames.restore();
  }
});

function pendingStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start(value) { controller = value; } });
  return {
    response: streamResponse(body),
    send(event: string) { controller.enqueue(encoder.encode(event)); },
    close() { controller.close(); },
  };
}

test('正常分片继续追加，已可见增量的终帧无需再次等动画帧', async () => {
  const stream = pendingStream();
  await openStream((path) => { expect(path).toBe(streamPath); return stream.response; });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await act(async () => stream.send(sseEvent('delta', { text: '首段次' })));
    await frames.next();
    expect(screen.getByText('首段')).toBeVisible();
    await act(async () => stream.send(sseEvent('delta', { text: '段。' })));
    expect(screen.getByText('首段次段')).toBeVisible();
    await act(async () => stream.send(done('权威终态')));
    expect(screen.getByText('权威终态')).toBeVisible();
    expect(screen.queryByText('首段次段')).not.toBeInTheDocument();
  } finally { frames.restore(); }
});

test.each([
  ['组合重音', 'e', '\u0301', 'e\u0301'],
  ['连接表情', '👩🏽‍', '🔧', '👩🏽‍🔧'],
])('真实 %s 跨 delta 且中间绘制时只展示完整前缀', async (_, head, tail, complete) => {
  const stream = pendingStream();
  await openStream((path) => { expect(path).toBe(streamPath); return stream.response; });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await act(async () => stream.send(sseEvent('delta', { text: `巡检${head}` })));
    await frames.next();
    expect(screen.getByText('巡检')).toBeVisible();
    expect(screen.queryByText(`巡检${head}`)).not.toBeInTheDocument();
    await act(async () => stream.send(sseEvent('delta', { text: `${tail}已` })));
    await frames.next();
    expect(screen.getByText(`巡检${complete}`)).toBeVisible();
    await act(async () => stream.send(done('权威终态')));
    expect(screen.getByText('权威终态')).toBeVisible();
  } finally { frames.restore(); }
});

test.each(['未收到增量', '隐藏页'])('%s直接提交终帧，不依赖动画帧', async (condition) => {
  const hidden = condition === '隐藏页';
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(hidden ? 'hidden' : 'visible');
  await openStream((path) => {
    expect(path).toBe(streamPath);
    return streamResponse((hidden ? sseEvent('delta', { text: '尚未展示' }) : '') + done('未找到依据'));
  });
  const frames = displayFrames();
  try {
    await sendQuestion();
    expect(screen.getByText('未找到依据')).toBeVisible();
    expect(screen.queryByText('尚未展示')).not.toBeInTheDocument();
    expect(screen.queryByRole('list', { name: '回答引用' })).not.toBeInTheDocument();
  } finally { visibility.mockRestore(); frames.restore(); }
});

test('单一组合字形也可展示，隐藏后立即提交权威终态并取消余帧', async () => {
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  await openStream((path) => {
    expect(path).toBe(streamPath);
    return streamResponse(sseEvent('delta', { text: '👩🏽‍🔧' }) + done('短答终态'));
  });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await frames.next();
    expect(screen.getByText('👩🏽‍🔧')).toBeVisible();
    visibility.mockReturnValue('hidden');
    fireEvent(document, new Event('visibilitychange'));
    expect(screen.getByText('短答终态')).toBeVisible();
    await frames.next();
    expect(screen.queryByText('👩🏽‍🔧')).not.toBeInTheDocument();
  } finally { visibility.mockRestore(); frames.restore(); }
});

test.each([
  ['断流', '回答在完成前已中断'], ['错误终止', '流式问答中断'],
])('%s清除已呈现增量，保留草稿且不会回放', async (reason, message) => {
  const stream = pendingStream();
  await openStream((path) => { expect(path).toBe(streamPath); return stream.response; });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await act(async () => stream.send(sseEvent('delta', { text: '作废的增量。' })));
    await frames.next();
    expect(screen.getByText('作废的增量')).toBeVisible();
    await act(async () => {
      if (reason === '断流') stream.close();
      else stream.send(sseEvent('error', { message }));
    });
    expect(screen.getByRole('alert')).toHaveTextContent(message);
    expect(screen.getByLabelText('问题')).toHaveValue(draft);
    await frames.next();
    expect(screen.queryByText('作废的增量')).not.toBeInTheDocument();
  } finally { frames.restore(); }
});

test.each(['切换知识空间', '卸载'])('%s立即清除旧增量，并阻止旧终帧剩余展示', async (exit) => {
  const { unmount } = await openStream((path) => {
    expect(path).toBe(streamPath);
    return streamResponse(sseEvent('delta', { text: '旧空间增量' }) + done('旧空间终态'));
  });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await frames.next();
    expect(screen.getByText('旧空')).toBeVisible();
    if (exit === '卸载') unmount();
    else fireEvent.change(screen.getByLabelText('知识空间'), { target: { value: '9' } });
    for (let index = 0; index < 5; index += 1) await frames.next();
    expect(screen.queryByText('旧空')).not.toBeInTheDocument();
    expect(screen.queryByText('旧空间终态')).not.toBeInTheDocument();
  } finally { frames.restore(); }
});

test('历史重新鉴权失败时清掉正在逐帧显示的受限正文', async () => {
  let allowed = true;
  await openStream((path) => {
    expect(path).toBe(streamPath);
    return streamResponse(sseEvent('delta', { text: '受限增量' }) + done('受限终态'));
  }, () => allowed);
  const frames = displayFrames();
  try {
    await sendQuestion();
    await frames.next();
    expect(screen.getByText('受')).toBeVisible();
    allowed = false;
    fireEvent.focus(window);
    expect(await screen.findByRole('alert')).toHaveTextContent('此空间已撤权');
    for (let index = 0; index < 5; index += 1) await frames.next();
    expect(screen.queryByText('受')).not.toBeInTheDocument();
    expect(screen.queryByText('受限终态')).not.toBeInTheDocument();
  } finally { frames.restore(); }
});

test('旧流的迟到终帧不能覆盖新历史答复', async () => {
  const stream = pendingStream();
  let previousSignal: AbortSignal | null | undefined;
  await openStream((path, options) => {
    if (path === streamPath) { previousSignal = options.signal; return stream.response; }
    expect(path).toBe('/api/v1/knowledge/spaces/8/questions/7');
    return Response.json({ id: 7, question: '旧问答', answer: '新选中的历史', citations: [] });
  });
  const frames = displayFrames();
  try {
    await sendQuestion();
    await act(async () => stream.send(sseEvent('delta', { text: '晚到的增量。' })));
    await frames.next();
    expect(screen.getByText('晚到的增量')).toBeVisible();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '旧问答' })); });
    expect(previousSignal?.aborted).toBe(true);
    await act(async () => stream.send(done('晚到的终态')));
    await frames.next();
    expect(screen.getByText('新选中的历史')).toBeVisible();
    expect(screen.queryByText('晚到的增量')).not.toBeInTheDocument();
    expect(screen.queryByText('晚到的终态')).not.toBeInTheDocument();
  } finally { frames.restore(); }
});
