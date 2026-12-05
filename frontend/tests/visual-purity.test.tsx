import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, test } from 'vitest';
import { ChangeInitialPassword, Login } from '../src/features/auth/Login';
import type { Profile } from '../src/features/system/types';
import { paths } from '../src/layout/navigation';
import { Workbench } from '../src/layout/Workbench';
import type { Api } from '../src/lib/api';

const frontend = process.cwd();
const version = /(?<![\w.])v?\d+\.\d+\.\d+(?:[-+][\w.-]+)?(?![\d.])/i;
const devCopy = /\bmock\b|演示身份|切换身份|开发专用|开发模式|调试入口|原型版本|实现范围|待开发/i;
const weightDeclaration = /\b(?:font-weight|fontWeight)\s*:\s*([^,;}\n]+)/gi;
const fontDeclaration = /(?:^|[{;])\s*font\s*:\s*([^;}]+)/gi;
const allowedWeights = ['400', '500', '600', 'inherit', 'normal'];
const forbiddenUtility = /\bfont-(?:bold|extrabold|black|light|extralight|thin)\b/;

const sourceFiles = readdirSync(join(frontend, 'src'), { recursive: true, encoding: 'utf8' })
  .filter((name) => /\.(?:ts|tsx|css)$/.test(name) && !/\.test\.tsx?$/.test(name))
  .map((name) => join('src', name));

function shorthandWeight(font: string) {
  const style = document.createElement('span').style;
  style.font = font.trim();
  return style.fontWeight;
}

test('源码规则识别大写 CSS 属性、内联字重及字重简写', () => {
  const inline = 'h1 { FONT-WEIGHT: 700 } const style = { fontWeight: 700 };';
  expect([...inline.matchAll(weightDeclaration)].map(([, value]) => value.trim())).toEqual(['700', '700']);
  const css = 'p { FONT: bold 13px serif; }';
  expect([...css.matchAll(fontDeclaration)].map(([, font]) => shorthandWeight(font))).toEqual(['bold']);
  expect(shorthandWeight('600 13px/1.6 serif')).toBe('600');
  expect(shorthandWeight('13px serif')).toBe('normal');
  expect(shorthandWeight('var(--font-body)')).toBe('');
});

test('产品源文件遵守版本标识、开发文案和字重约束', () => {
  for (const name of ['index.html', ...sourceFiles]) {
    const source = readFileSync(join(frontend, name), 'utf8');
    for (const pattern of [version, devCopy, forbiddenUtility]) {
      expect(source, name).not.toMatch(pattern);
    }
    for (const declaration of source.matchAll(weightDeclaration)) {
      expect(allowedWeights, name).toContain(declaration[1].trim().replace(/^(['"])(.*)\1$/, '$2'));
    }
    if (name.endsWith('.css')) {
      for (const [, font] of source.matchAll(fontDeclaration)) {
        const weight = shorthandWeight(font);
        if (weight) expect(allowedWeights, name).toContain(weight);
      }
    }
  }
});

test('精密工业白色彩和三档布局断点由工作台样式定义', () => {
  const styles = readFileSync(join(frontend, 'src/styles/index.css'), 'utf8');
  const tokens = {
    'bg-canvas': '#F6F8FA', 'bg-surface': '#FFFFFF', 'bg-sidebar': '#FAFBFD',
    'border-default': '#E5EAF0', 'border-subtle': '#F1F5F9',
    'text-primary': '#0F172A', 'text-body': '#334155', 'text-secondary': '#475569',
    'text-muted': '#64748B', 'text-subtle': '#94A3B8',
    'accent-enterprise': '#1D4ED8', 'accent-enterprise-bg': '#EFF6FF',
    'accent-fde': '#4338CA', 'accent-fde-bg': '#EEF2FF',
    'status-ok': '#059669', 'status-ok-dot': '#10B981', 'status-ok-bg': '#F0FDF4',
    'status-warn': '#B45309', 'status-warn-dot': '#D97706', 'status-warn-bg': '#FFFBEB',
    'status-error': '#DC2626', 'status-error-bg': '#FEF2F2',
    'highlight-clause': '#FEF9C3', 'highlight-clause-line': '2.5px solid #CA8A04',
  };
  const declarations = Object.fromEntries(
    [...styles.matchAll(/--([\w-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()]),
  );
  expect(declarations).toMatchObject(tokens);
  expect(styles).toMatch(/grid-template:[^;]*\/\s*204px\s+minmax\(0,\s*1fr\)/);
  expect(styles).toMatch(/@media\s*\(width < 1180px\)\s*{[^}]*grid-template-columns:\s*184px/);
  expect(styles).toMatch(/@media\s*\(width < 860px\)\s*{[^}]*\/\s*minmax\(0,\s*1fr\)/);
});

function expectPureDom(root: HTMLElement) {
  const text = [
    root.textContent,
    ...Array.from(root.querySelectorAll('[title], [aria-label], [placeholder]'))
      .flatMap((node) => ['title', 'aria-label', 'placeholder'].map((name) => node.getAttribute(name))),
  ].join(' ');
  expect(text).not.toMatch(version);
  expect(text).not.toMatch(devCopy);
}

test('登录和初始改密只呈现账号操作', () => {
  const unusedApi: Api = () => Promise.reject(new Error('本用例无网络操作'));
  const { container, rerender } = render(<Login api={unusedApi} onLogin={() => {}} />);
  expect(screen.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  expectPureDom(container);
  rerender(<ChangeInitialPassword api={unusedApi} onChanged={() => {}} onCancel={() => {}} />);
  expect(screen.getByRole('dialog', { name: '修改初始密码' })).toBeVisible();
  expectPureDom(container);
});

test.each([true, false])('工作台按 FDE 权限裁剪真实导航，is_fde_admin=%s', (isAdmin) => {
  const profile: Profile = {
    workspace_id: 1, user_id: 1, username: isAdmin ? 'fde_admin' : 'operator',
    is_fde_admin: isAdmin, role_ids: [], dept_id: null, dept_descendants: [], permissions: [],
  };
  const { container } = render(<MemoryRouter><Workbench
    profile={profile} workspaces={[{ id: 1, code: 'factory-a', name: '精工制造' }]}
    workspaceId={1} onWorkspace={() => {}} onLogout={() => {}}
  /></MemoryRouter>);
  const navigation = within(screen.getByRole('navigation', { name: '工作台导航' }));
  expect(navigation.getAllByRole('heading').map((heading) => heading.textContent)).toEqual([
    '经营分析', '文档知识', '数据与本体', '服务与权限', ...(isAdmin ? ['FDE 入企治理'] : []),
  ]);
  const links = navigation.getAllByRole('link').map((link) => link.getAttribute('href'));
  expect(links.filter((route) => route?.startsWith('/fde/'))).toEqual(isAdmin ? [paths.fdeChecklist, paths.fdeArchive] : []);
  expect(links.includes(paths.settings)).toBe(isAdmin);
  expectPureDom(container);
});
