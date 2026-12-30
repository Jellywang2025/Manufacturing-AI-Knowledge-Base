import { expect, test } from 'vitest';
import { detailPath } from '../src/features/history/api';
import { availableHistory, historyStatuses, statusLabel, type Kind } from '../src/features/history/catalog';
import type { Profile } from '../src/features/system/types';
import { assistantRoute, homeFor, pageAllows, routeAt, visibleNavigation } from '../src/routes/registry';

test('首访按当前路由复用页面加载器，登录与原卡入口不加载管理页', async () => {
  expect(await routeAt('/knowledge/rule-assets')?.preload?.()).toHaveProperty('RuleAssetsPage');
  expect(await routeAt('/business/inbox')?.preload?.()).toHaveProperty('InboxPage');
  expect(await routeAt('/history')?.preload?.()).toHaveProperty('HistoryPage');
  expect(await routeAt('/system/im')?.preload?.()).toHaveProperty('ImPage');
  expect(routeAt('/system/organization')?.preload).toBeUndefined();
  expect(routeAt('/im/oauth/wecom/callback')?.preload).toBeUndefined();
  expect(routeAt('/')?.preload).toBeUndefined();
});

function profile(permissions: string[], is_fde_admin = false): Profile {
  return {
    workspace_id: 1, user_id: 9, username: '华兴', is_fde_admin, data_scope: 'ALL',
    role_ids: [1], dept_id: null, dept_descendants: [], permissions,
  };
}

const pages = (user: Profile) => visibleNavigation(user).flatMap((group) => group.routes.map(({ path }) => path));

test('从业务首页和统一助手进入本人待办，回收后两个入口均关闭', () => {
  const user = profile(['harness:read']);
  expect(homeFor(user)).toBe('/business/inbox');
  expect(pageAllows(assistantRoute, user)).toBe(true);
  expect(pageAllows(assistantRoute, profile([]))).toBe(false);
  expect(pages(profile([]))).not.toContain('/business/inbox');
  expect(homeFor(profile(['analytics:overview:read', 'harness:read']))).toBe('/analysis/overview');
  expect(pages(profile(['rules:activate']))).toContain('/business/inbox');
});

test('仅授原单读权的规则读者可看相应特批，不能代管办公平台账号', () => {
  const reader = profile(['rules:read']);
  expect(pages(reader)).toContain('/knowledge/rule-assets');
  expect(availableHistory(reader)).toContain('rule_guide_version');
  expect(availableHistory(reader)).not.toContain('rule_exception');
  const finance = profile(['rules:read', 'analytics:metric:receivables']);
  expect(availableHistory(finance)).toContain('rule_exception');
  expect(availableHistory({ ...finance, data_scope: 'SELF_ONLY' })).not.toContain('rule_exception');
  const admin = profile([], true);
  expect(pages(admin)).toContain('/system/im');
  expect(availableHistory(admin)).toContain('im_sync');
  expect(availableHistory(admin)).not.toContain('harness_proposal');
  expect(pages(finance)).not.toContain('/system/im');
  expect(pageAllows(routeAt('/system/im')!, finance)).toBe(false);
  expect(availableHistory(finance)).not.toContain('im_sync');
});

test.each<[Kind, string, string]>([
  ['im_sync', 'cancelled', '已取消'],
  ['im_delivery', 'awaiting_code', '等待原卡取码'],
  ['im_delivery', 'read_latest', '请查看最新提案'],
  ['im_receipt', 'superseded', '已被替代'],
])('历史筛选覆盖 %s 的 %s 状态', (kind, status, label) => {
  expect(historyStatuses([kind])).toContain(status);
  expect(statusLabel(status)).toBe(label);
});

test.each<[Kind, string]>([
  ['rule_rule_version', '/knowledge/rule-assets/3/version-entries/7'],
  ['rule_guide_event', '/knowledge/rule-assets/3/events/7'],
  ['rule_exception_revoked', '/knowledge/rule-assets/exceptions/7'],
  ['harness_proposal', '/harness/proposals/3/history/7'],
  ['im_receipt', '/im/history/7'],
])('追溯明细按公开路径回读 %s', (kind, url) => {
  expect(detailPath(1, { kind, id: '7', parent: 3 })).toBe(url);
  if (url.includes('/3/')) expect(detailPath(1, { kind, id: '7', parent: undefined })).toBeNull();
});
