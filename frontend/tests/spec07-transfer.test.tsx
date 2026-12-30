import { App } from 'antd';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { TransferPack } from '../src/features/transfer-pack';
import type { Api } from '../src/lib/api';

test('迁厂预览使用文件并要求显式确认，应用后重取历史', async () => {
  const file = new File(['{"schema_version":1,"sections":{"roles":[]}}'], 'factory.json', { type: 'application/json' });
  const staged = { id: 8, version: 1, status: 'preview', conflicts: [],
    changes: [
      { section: 'roles', code: 'quality-reader', action: 'add' },
      { section: 'guides', code: 'guide-local-review', action: 'add', needs_local_review: true },
    ] };
  const api = vi.fn(async (path: string, options?: { body?: object }) => {
    if (path.endsWith('/previews')) {
      expect(options?.body).toBeInstanceOf(FormData);
      expect((options?.body as FormData).get('file')).toMatchObject({ name: 'factory.json' });
      return staged;
    }
    if (path.endsWith('/apply')) {
      expect(options?.body).toEqual({ version: 1 });
      return { ...staged, version: 2, status: 'applied' };
    }
    return { items: [], limit: 20, offset: 0, total: 0 };
  });
  const user = userEvent.setup();
  const { container } = render(<App><TransferPack api={api as Api} workspaceId={12} /></App>);
  await user.click(screen.getByRole('button', { name: '导入到当前工厂' }));
  const input = container.ownerDocument.querySelector<HTMLInputElement>('input[type=file]');
  expect(input).not.toBeNull();
  await user.upload(input!, file);
  await user.click(screen.getByRole('button', { name: '预览差异' }));
  const apply = await screen.findByRole('button', { name: '确认应用配置' });
  expect(apply).toBeDisabled();
  expect(screen.getByText('待本地补齐')).toBeVisible();
  await user.click(screen.getByLabelText('我已核对目标工厂与配置差异'));
  await user.click(apply);
  expect(await screen.findByText('配置已应用')).toBeVisible();
  expect(screen.getByText(/待补项目已加入本地复核/)).toBeVisible();
  expect(api.mock.calls.filter(([path]) => path.endsWith('/apply'))).toHaveLength(1);
  expect(api.mock.calls.filter(([path]) => path.includes('/history?')).length).toBeGreaterThan(1);
});
