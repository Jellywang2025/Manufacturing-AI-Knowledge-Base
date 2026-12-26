import type { CSSObject, StyleProvider } from '@ant-design/cssinjs';
import type { ComponentProps } from 'react';

type Transformer = NonNullable<ComponentProps<typeof StyleProvider>['transformers']>[number];

const invalidSearch = 'div$.ant-pro-table-search';
const validSearch = 'div.ant-pro-table-search';

function replaceFilterSelector(css: CSSObject): CSSObject {
  let result = css;
  for (const [key, value] of Object.entries(css)) {
    if (!value || typeof value !== 'object' || Object.getPrototypeOf(value) !== Object.prototype) continue;
    const child = replaceFilterSelector(value as CSSObject);
    if (key === invalidSearch || child !== value) {
      if (result === css) result = { ...css };
      if (key === invalidSearch) {
        delete result[key];
        result[validSearch] = { ...child, ...(css[validSearch] as CSSObject | undefined) };
      } else {
        result[key] = child;
      }
    }
  }
  return result;
}

// ProTable 3.21 遗留选择器只影响筛选工具栏样式，限定到公开样式转换器修复。
export const proTableSearchTransformer: Transformer = { visit: replaceFilterSelector };
