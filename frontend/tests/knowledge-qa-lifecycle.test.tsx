import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

test('切换知识空间清除旧回答，即使上一空间的提问在切换后才完成', async () => {
  let resolveResponse!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { resolveResponse = resolve; });
  let previousRequest: AbortSignal | null | undefined;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, '');
    if (path === '/auth/me') return Response.json({
      user_id: 7, workspace_id: 19, is_fde_admin: false, username: '资料经办人',
      permissions: ['knowledge:read'],
    });
    if (path === '/workspaces') return Response.json([{ id: 19, code: 'forge', name: '锻造厂' }]);
    if (path === '/knowledge/spaces') return Response.json([{ id: 4, name: '采购' }, { id: 5, name: '售后' }]);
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
  }));
  sessionStorage.setItem('makb.session', 'space-lifecycle-session');
  render(<MemoryRouter initialEntries={['/knowledge/chat']}><App /></MemoryRouter>);

  const user = userEvent.setup();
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
