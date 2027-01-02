import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App } from 'antd';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { InboxPage, InboxPanel } from '../src/features/harness';
import { QualityAndGap } from '../src/features/ingestion/quality-and-gap/QualityAndGap';
import { BrowserSearchProvider } from '../src/lib/use-optional-search';
import { MetricsPage } from '../src/features/ontology/open/MetricsPage';
import type { Profile } from '../src/features/system/types';
import { ApiError, type Api } from '../src/lib/api';
import type { PageContext } from '../src/routes/page';

const profile: Profile = {
  workspace_id: 7, user_id: 3, username: 'finance', is_fde_admin: false, data_scope: 'ALL',
  role_ids: [1], dept_id: 2, dept_descendants: [],
  permissions: ['ontology:ruling:read', 'ontology:ruling:confirm', 'harness:read'],
};

function tree(path: string, page: ReactNode, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return <QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>
    <BrowserSearchProvider><App>{page}</App></BrowserSearchProvider>
  </MemoryRouter></QueryClientProvider>;
}

const metric = {
  id: 42, name: '重点指标待签字', active: true, owner_user_id: 3, status: 'pending',
  spec: { label: '交付率', unit: '%', version: 1, candidates: [] }, positions: [], latest: null, effective: null,
};
const legacy = {
  id: 51, name: '既有交付裁决',
  owner: { user_id: 3, username: 'finance' },
  comparison: [], provenance: { raw_doc_nos: [] },
};

function fakeApi({ metricStatus = 'pending', legacyVersions = [], failDetail = false }:
  { metricStatus?: string; legacyVersions?: unknown[]; failDetail?: boolean } = {}) {
  return vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
    options?.headers?.(new Headers({ 'X-Total-Count': '0' }));
    if (path === '/ontology/metrics/42') {
      if (failDetail) throw new ApiError(403, '当前权限不可查看');
      return { ...metric, status: metricStatus };
    }
    if (path === '/ontology/rulings/51') return legacy;
    if (path === '/ontology/rulings/51/versions') return legacyVersions;
    return [];
  });
}

afterEach(cleanup);

it('经营助手链接仅打开指定工作空间的原卡，撤权后不显示旧事实', async () => {
  const path = '/business/inbox?workspace=7&proposal=306';
  const api = vi.fn(async () => ({
    workspace_id: 7, proposal_id: 306, version: 1, risk: 'assistant', fact_version: 'v1',
    status: 'pending', actions: ['approve', 'reject'], options: [], impact: {},
    facts: { order_no: 'HX-SO-CASH-A', action_label: '暂停发货' },
  }));
  const context = { api, workspace: { id: 7 }, allows: () => true } as unknown as PageContext;
  const view = render(tree(path, <InboxPage context={context} />));
  expect(await screen.findByText('HX-SO-CASH-A')).toBeVisible();
  expect(screen.getByRole('button', { name: /^驳\s*回$/ })).toBeVisible();
  expect(api).toHaveBeenCalledWith('/harness/proposals/306', expect.any(Object));
  view.rerender(tree(path, <InboxPage context={{ ...context, allows: () => false }} />));
  expect(screen.getByText('未找到可访问的提案')).toBeVisible();
  expect(screen.queryByText('HX-SO-CASH-A')).toBeNull();
});

it('从收件箱直达多指标裁决目标，并随本人确认权限收回隐藏办理', async () => {
  const fake = fakeApi();
  const api = fake as unknown as Api;
  const url = '/data/metrics?workspace=7&metric=42';
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const screenState = render(tree(url, <MetricsPage api={api} profile={profile} hasWorkspace />, client));
  expect(await screen.findByRole('button', { name: '签字生效' })).toBeVisible();
  expect(fake).toHaveBeenCalledWith('/ontology/metrics/42', expect.any(Object));

  screenState.rerender(tree(url, <MetricsPage api={api}
    profile={{ ...profile, permissions: ['ontology:ruling:read'] }} hasWorkspace />, client));
  expect(screen.getByText('当前账号无法办理此裁决待办')).toBeVisible();
  expect(screen.queryByRole('button', { name: '签字生效' })).toBeNull();
});

it('既有裁决链接打开对应页签和原卡，已确认卡显示待办失效', async () => {
  const fake = fakeApi({ legacyVersions: [{ id: 1 }] });
  const api = fake as unknown as Api;
  render(tree('/data/metrics?workspace=7&ruling=51', <MetricsPage api={api} profile={profile} hasWorkspace />));
  expect(await screen.findByRole('tab', { name: '既有交付裁决', selected: true })).toBeVisible();
  expect(await screen.findByText('此裁决待办已失效')).toBeVisible();
  expect(fake).toHaveBeenCalledWith('/ontology/rulings/51', expect.any(Object));
  expect(fake).toHaveBeenCalledWith('/ontology/rulings/51/versions', expect.any(Object));
});

it.each([
  '/data/metrics?workspace=9&metric=42',
  '/data/metrics?metric=42',
  '/data/metrics?workspace=7&metric=42&metric=42',
  '/data/metrics?workspace=7&metric=2147483648',
  '/data/metrics?workspace=7&metric=42&ruling=51',
])('阻断不明确或跨空间裁决地址 %s', (url) => {
  const fake = fakeApi();
  render(tree(url, <MetricsPage api={fake as unknown as Api} profile={profile} hasWorkspace />));
  expect(screen.getByText('裁决链接无效或不属于当前工作空间')).toBeVisible();
  expect(fake).not.toHaveBeenCalledWith('/ontology/metrics/42', expect.any(Object));
});

it('服务端拒绝读取后不展示任何裁决处置动作', async () => {
  const fake = fakeApi({ failDetail: true });
  render(tree('/data/metrics?workspace=7&metric=42',
    <MetricsPage api={fake as unknown as Api} profile={profile} hasWorkspace />));
  expect(await screen.findByRole('alert')).toBeVisible();
  expect(screen.queryByRole('button', { name: '签字生效' })).toBeNull();
});

it('首页待办全部入口与闸门链接保留所选企业空间', async () => {
  const api: Api = async <T,>() => ({
    items: [{ kind: 'ruling', id: 42, title: '重点指标待签字', url: '/data/metrics?workspace=7&metric=42' }],
    limit: 3, offset: 0, total: 1,
  }) as T;
  const context = {
    api, profile, workspace: { id: 7, code: 'hx', name: '华兴' }, wrongWorkspace: false,
    allows: (key: string) => profile.permissions.includes(key),
  } as PageContext;
  render(tree('/', <InboxPanel context={context} />));
  expect(screen.getByRole('link', { name: '查看全部待办' })).toHaveAttribute('href', '/business/inbox?workspace=7');
  await waitFor(() => expect(screen.getByRole('link', { name: '重点指标待签字' })).toHaveAttribute(
    'href', '/data/metrics?workspace=7&metric=42',
  ));
});

it.each(['OPEN', 'RESOLVED'] as const)('销售专员从待办打开指定缺口时使用原缺口读权限 %s', async (status) => {
  const fake = vi.fn(async (path: string) => {
    if (path !== '/ingestion/data-gaps/18') throw new Error(`非预期接口 ${path}`);
    return {
      id: 18, workspace_id: 7, title: '签收日期待补录', gap_type: 'custom',
      affected_scope: '销售交付', degradation_strategy: '待补依据', owner_name: '销售专员',
      target_table: 'raw_shipments', target_field: 'customer_signed_at',
      status, supplement_row_count: 0,
    };
  });
  render(tree('/data/quality?section=gaps&workspace=7&inboxGap=18',
    <QualityAndGap api={fake as unknown as Api} workspace={{ id: 7, code: 'hx', name: '华兴' }} token="web"
      logout={vi.fn()} profile={{ ...profile, permissions: ['ingestion:gap:read', 'ingestion:gap:upload'] }} />));
  if (status === 'OPEN') {
    expect(await screen.findByText('签收日期待补录')).toBeVisible();
  } else {
    expect(await screen.findByText('该数据缺口已办理。')).toBeVisible();
    expect(screen.queryByText('签收日期待补录')).toBeNull();
    expect(screen.queryByRole('button', { name: /上传|编辑|删除/ })).toBeNull();
  }
  expect(fake.mock.calls.map(([path]) => path)).toEqual(['/ingestion/data-gaps/18']);
});
