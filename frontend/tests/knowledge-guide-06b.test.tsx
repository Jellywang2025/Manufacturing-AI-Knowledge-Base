import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { KnowledgeChat } from '../src/features/knowledge/chat/KnowledgeChat';
import { createQuestionStream } from '../src/features/knowledge/chat/question-stream';
import { createLibraryTransfer } from '../src/features/knowledge/library/api';
import { createApi } from '../src/lib/api';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';

test('助手只按需读取已启用指导书，保留原问题并由用户确认提问', async () => {
  const user = userEvent.setup();
  const root = '/api/v1/knowledge';
  const guidePath = root + '/rule-assets/guides?object_type=commitment';
  const requests = vi.fn(async (address: string) => {
    if (address === root + '/spaces') return Response.json([{ id: 9, name: '华兴' }]);
    if (address === root + '/spaces/9/questions') return Response.json([]);
    if (address === guidePath) return Response.json([{
      asset_id: 7, version: 3, title: '重点订单延期核对指导书', object_type: 'commitment',
      steps: [{ phase: 'query', title: '核对承诺与签收', instruction: '读取已签收量', skill_template: '列出签收出处。' }],
    }]);
    return Response.json({}, { status: 404 });
  });
  vi.stubGlobal('fetch', requests);
  const props = {
    api: createApi('fixture', 2), transfer: createLibraryTransfer('fixture', 2, vi.fn()),
    stream: createQuestionStream('fixture', 2, vi.fn()), hasWorkspace: true, canRead: true,
  };
  const view = (enabled: boolean) => <WorkbenchTheme><KnowledgeChat {...props} canUseGuides={enabled} /></WorkbenchTheme>;
  const chat = render(view(false));
  await screen.findByRole('option', { name: '华兴' });
  await user.selectOptions(screen.getByLabelText('知识空间'), '9');
  const question = await screen.findByLabelText('问题');
  fireEvent.change(question, { target: { value: '请核对 SO-002' } });
  expect(screen.queryByText('按场景指导书提问')).not.toBeInTheDocument();
  chat.rerender(view(true));
  await user.click(screen.getByText('按场景指导书提问'));
  expect(requests.mock.calls.some(([url]) => url === guidePath)).toBe(false);
  await user.selectOptions(screen.getByLabelText('业务对象'), 'commitment');
  expect(await screen.findByText('重点订单延期核对指导书 · 第 3 版')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '插入提问模板' }));
  expect(question).toHaveValue('请核对 SO-002\n列出签收出处。');
  expect(requests.mock.calls.map(([url]) => url)).toEqual([root + '/spaces', root + '/spaces/9/questions', guidePath]);
  chat.rerender(view(false));
  expect(screen.queryByText('核对承诺与签收', { exact: false })).not.toBeInTheDocument();
});
