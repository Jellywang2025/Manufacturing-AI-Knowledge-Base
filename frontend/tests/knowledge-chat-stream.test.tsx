import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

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
          const delta = encoder.encode('event: delta\r\ndata: {"text":"首段正文"}\r\n\r\n');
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
