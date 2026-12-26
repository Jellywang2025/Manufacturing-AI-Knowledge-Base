import { render, screen, waitFor, within } from '@testing-library/react';
import { expect, test, vi } from 'vitest';
import { ChangeDiff } from '../src/components/diff/ChangeDiff';

test('在浏览器禁止 Blob Worker 时仍显示同一区域的真实新旧差异', async () => {
  const blockedWorker = vi.fn(function () {
    throw new DOMException('内容安全策略禁止启动 Blob Worker', 'SecurityError');
  });
  vi.stubGlobal('Worker', blockedWorker);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:http://localhost/disabled-diff-worker'; }
  });

  const common = Array.from({ length: 200 }, (_, index) => `sku_${index}: allocated`).join('\n');
  render(<ChangeDiff before={`${common}\nwarehouse: 北仓甲`} after={`${common}\nwarehouse: 南库乙`} />);

  const comparison = within(screen.getByRole('region', { name: '变更对比' }));
  await waitFor(() => {
    expect(comparison.getByText(/北仓甲/)).toBeVisible();
    expect(comparison.getByText(/南库乙/)).toBeVisible();
  });
  expect(blockedWorker).not.toHaveBeenCalled();
});
