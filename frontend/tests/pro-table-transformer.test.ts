import { expect, test } from 'vitest';
import { proTableSearchTransformer } from '../src/theme/pro-table-transformer';

test('筛选样式适配只合并实际的无效键，保留相似规则和正确声明', () => {
  const original = {
    '.ant-pro-table-list-toolbar': {
      'div$.ant-pro-table-search': { padding: 4, margin: 2 },
      'div.ant-pro-table-search': { padding: 8, color: 'red' },
      'div$.ant-pro-table-search-extra': { color: 'blue' },
    },
    '.related': { display: 'flex' },
  };
  const transform = proTableSearchTransformer.visit!;
  const corrected = transform(original);
  expect(corrected).toEqual({
    '.ant-pro-table-list-toolbar': {
      'div.ant-pro-table-search': { padding: 8, margin: 2, color: 'red' },
      'div$.ant-pro-table-search-extra': { color: 'blue' },
    },
    '.related': { display: 'flex' },
  });
  expect(transform(corrected)).toBe(corrected);
  expect(original['.ant-pro-table-list-toolbar']).toHaveProperty(['div$.ant-pro-table-search']);
});
