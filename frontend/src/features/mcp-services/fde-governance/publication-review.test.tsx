import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test } from 'vitest';
import { ApiError, type Api } from '../../../lib/api';
import { FdeGovernance } from './FdeGovernance';

test('黄灯告警变更后必须重新审阅并确认当前告警', async () => {
  const originalRevision = '1'.repeat(64);
  const currentRevision = '2'.repeat(64);
  const submitted: unknown[] = [];
  const draft = {
    id: 1, kind: 'publication', title: '调整企业 MCP 发布状态', status: 'PENDING',
    arguments: { published: true }, review_url: '/services/mcp/fde?draft=1',
  };
  const api: Api = async <T,>(path: string, options?: Parameters<Api>[1]) => {
    if (path.endsWith('/drafts/1')) return draft as T;
    if (path.endsWith('/drafts/1/confirm')) {
      submitted.push(options?.body);
      if (submitted.length === 1) throw new ApiError(409, '请重新查看并确认当前数据缺口及调用限制');
      return { ...draft, status: 'CONFIRMED' } as T;
    }
    if (path.endsWith('/readiness')) return {
      status: 'yellow', blockers: [],
      warnings: [{ code: 'receipt', message: submitted.length ? '新的签收缺口' : '原来的签收缺口', limitation: '仅包含已核对签收' }],
      warning_revision: submitted.length ? currentRevision : originalRevision,
    } as T;
    throw new Error('未预期的治理请求 ' + path);
  };
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/services/mcp/fde?draft=1']}>
    <FdeGovernance api={api} workspace={{ id: 23, code: 'test-plant', name: '合成工作空间' }} wrongWorkspace={false} />
  </MemoryRouter>);

  await screen.findByText('原来的签收缺口');
  await user.click(screen.getByRole('button', { name: '确认生效' }));
  const priorDialog = within(screen.getByRole('dialog'));
  expect(priorDialog.getByText('原来的签收缺口')).toBeVisible();
  await user.click(priorDialog.getByRole('button', { name: '确认生效' }));
  expect(await screen.findByText('新的签收缺口')).toBeVisible();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(submitted).toEqual([{ warning_revision: originalRevision }]);

  await user.click(screen.getByRole('button', { name: '确认生效' }));
  const currentDialog = within(screen.getByRole('dialog'));
  expect(currentDialog.getByText('新的签收缺口')).toBeVisible();
  await user.click(currentDialog.getByRole('button', { name: '确认生效' }));
  expect(await screen.findByText('已确认')).toBeVisible();
  expect(submitted).toEqual([{ warning_revision: originalRevision }, { warning_revision: currentRevision }]);
});
