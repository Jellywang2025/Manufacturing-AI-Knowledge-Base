import { App } from 'antd';
import { useState } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { TransferLocalReview } from '../src/features/transfer-pack/TransferLocalReview';
import type { Api } from '../src/lib/api';

test('刷新发现复核单换版后，必须重新选择本厂配置才能提交', async () => {
  const initial = { section: 'milestones', code: 'local-milestone', version: 1, status: 'pending',
    bound_id: null, occupied_id: null };
  const target = { id: 23, name: '本厂质量巡检', revision: 'a'.repeat(64) };
  let review = initial;
  const api = vi.fn(async (path: string, options?: { method?: string; body?: object }) => {
    if (options?.method === 'PUT') {
      expect(options.body).toEqual({
        target_id: target.id, revision: target.revision, review_version: 2, fields: {}, relations: {},
      });
      return review;
    }
    if (path.includes('/milestones/')) {
      return { ...review, definition: { title: '质量里程碑' }, candidates: [target], total: 1 };
    }
    return { items: [review], total: 1 };
  });
  function ReviewPage() {
    const [revision, setRevision] = useState(0);
    return <TransferLocalReview api={api as Api} workspaceId={7} revision={revision}
      refresh={() => setRevision((previous) => previous + 1)} />;
  }
  const user = userEvent.setup();
  render(<App><ReviewPage /></App>);
  await user.click(await screen.findByRole('button', { name: '核对本地配置' }));
  await user.click(await screen.findByRole('combobox', { name: '选择目标配置' }));
  await user.click(await screen.findByText('本厂质量巡检 #23'));
  const confirm = () => screen.getByRole('button', { name: '关联已就绪配置' });
  expect(confirm()).toBeEnabled();

  review = { ...initial, version: 2 };
  await user.click(screen.getByRole('button', { name: '重新读取复核状态' }));
  expect(await screen.findByText('复核单或候选已变化，请重新选择并核对')).toBeVisible();
  expect(confirm()).toBeDisabled();
  expect(api.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false);

  await user.click(screen.getByRole('combobox', { name: '选择目标配置' }));
  await user.click(await screen.findByText('本厂质量巡检 #23'));
  await user.click(confirm());
  await waitFor(() => expect(api.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1));
});
