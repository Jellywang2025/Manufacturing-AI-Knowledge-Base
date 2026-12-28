import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../../lib/api';
import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import { createLibraryTransfer } from '../library/api';
import { KnowledgeChat } from './KnowledgeChat';
import { createQuestionStream } from './question-stream';

const spaces = '/api/v1/knowledge/spaces';
const questions = `${spaces}/42/questions`;
const prior = { id: 8, question: '原有问题', answer: '原有答复', citations: [] };
const draft = '这笔签收数量是多少？';

async function openChat() {
  const user = userEvent.setup();
  render(<WorkbenchTheme><KnowledgeChat api={createApi('fixture', 42)} transfer={createLibraryTransfer('fixture', 42, () => {})}
    stream={createQuestionStream('fixture', 42, () => {})} hasWorkspace canRead /></WorkbenchTheme>);
  await screen.findByRole('option', { name: '合成空间' });
  await user.selectOptions(screen.getByRole('combobox', { name: '知识空间' }), '42');
  await screen.findByRole('button', { name: prior.question });
  return user;
}

test.each([
  '问答索引暂未就绪，请稍后重试',
  '问答检索暂忙，请稍后重试',
  '可用资料或模型设置已变化，请重新提问',
])('等待说明使用条件句，失败保留原错误、草稿和用户主动重提入口：%s', async (detail) => {
  let resolveFirst!: (response: Response) => void;
  const first = new Promise<Response>((resolve) => { resolveFirst = resolve; });
  const sent: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (path: string, options: RequestInit) => {
    if (path === spaces) return Response.json([{ id: 42, name: '合成空间' }]);
    if (path === `${questions}/stream` && options.method === 'POST') {
      sent.push(options.body);
      return sent.length === 1 ? first : new Response(`event: done\ndata: ${JSON.stringify({
        id: 9, question: draft, answer: '合成签收答复', citations: [],
      })}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } });
    }
    if (path === questions) return Response.json([prior]);
    throw new Error('非预期问答请求 ' + path);
  }));
  const user = await openChat();
  const input = screen.getByRole('textbox', { name: '问题' });
  const submit = screen.getByRole('button', { name: '提问' });
  await user.type(input, draft);
  await user.click(submit);

  expect(screen.getByRole('status')).toHaveTextContent('正在检索资料');
  expect(screen.getByRole('status')).toHaveTextContent('如果资料索引尚未就绪');
  expect(submit).toBeDisabled();
  expect(sent).toEqual([JSON.stringify({ question: draft })]);

  resolveFirst(Response.json({ detail }, { status: 409 }));
  const error = await screen.findByRole('alert');
  expect(error).toHaveTextContent(detail);
  expect(error).toHaveTextContent('问题已保留');
  expect(error).toHaveTextContent('再次点击「提问」');
  expect(input).toHaveValue(draft);
  expect(screen.queryByRole('status')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: prior.question })).toBeVisible();
  expect(sent).toHaveLength(1);

  await user.click(submit);
  expect(await screen.findByText('合成签收答复')).toBeVisible();
  expect(sent).toEqual([JSON.stringify({ question: draft }), JSON.stringify({ question: draft })]);
});

test('已有答复撤权后清除内容，历史失败保留原错误且没有重新提问提示', async () => {
  let revoked = false;
  const fetch = vi.fn(async (path: string, options: RequestInit) => {
    expect(options.method).toBe('GET');
    if (path === spaces) return Response.json([{ id: 42, name: '合成空间' }]);
    if (path === questions) return Response.json(revoked ? [] : [prior]);
    if (path === `${questions}/${prior.id}`) {
      return revoked ? Response.json({ detail: '当前资料已撤权' }, { status: 404 }) : Response.json(prior);
    }
    throw new Error('非预期历史请求 ' + path);
  });
  vi.stubGlobal('fetch', fetch);
  const user = await openChat();
  await user.click(screen.getByRole('button', { name: prior.question }));
  expect(await screen.findByText(prior.answer)).toBeVisible();

  revoked = true;
  fireEvent.focus(window);
  expect(await screen.findByRole('alert')).toHaveTextContent('当前资料已撤权');
  expect(screen.queryByText(prior.answer)).not.toBeInTheDocument();
  expect(screen.getByRole('alert')).not.toHaveTextContent('再次点击「提问」');
  expect(fetch.mock.calls.every(([, options]) => options.method === 'GET')).toBe(true);
});
