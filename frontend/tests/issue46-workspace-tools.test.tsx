import { QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useEffect } from 'react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import { createReportDownload } from '../src/features/analytics/reports/api';
import { createAttachmentTransfer } from '../src/features/fde-checklist/api';
import { createLibraryTransfer } from '../src/features/knowledge/library/api';
import { WorkspacePicker } from '../src/layout/WorkspaceTools';
import { createApi } from '../src/lib/api';
import { makeQueryClient } from '../src/lib/use-resource';
import type { PageContext } from '../src/routes/page';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';

const workspaces = [{ id: 1, code: 'fixture-a', name: '车间甲' }, { id: 2, code: 'fixture-b', name: '车间乙' }];
const permissions = ['analytics:overview:read', 'ontology:mapping:read', 'knowledge:read'];
const searchName = '工作台快搜';
const manageName = '工作空间管理';
const createName = '创建 OTC 实景演示工作空间';

function pageContext({ admin = false, space = workspaces[0], signal = new AbortController().signal } = {}): PageContext {
  const token = 'test-session';
  const logout = vi.fn();
  return {
    token, logout, signal, api: createApi(token, space.id || null, logout, signal),
    workspace: space.id ? space : undefined, workspaces: space.id ? workspaces : [], wrongWorkspace: false,
    profile: {
      workspace_id: space.id || null, user_id: 5, username: '合成操作员', is_fde_admin: admin,
      role_ids: [6], dept_id: 1, dept_descendants: [], permissions, data_scope: 'ALL',
    },
    allows: (code) => admin || permissions.includes(code), onWorkspaceCreated: vi.fn(),
    attachmentTransfer: createAttachmentTransfer(token, space.id || null, logout, signal),
    libraryTransfer: createLibraryTransfer(token, space.id || null, logout, signal),
    reportDownload: createReportDownload(token, space.id || null, logout, signal),
  };
}

function Location({ onNavigate }: { onNavigate: (address: string) => void }) {
  const { key, pathname, search } = useLocation();
  useEffect(() => { onNavigate(pathname + search); }, [key, onNavigate, pathname, search]);
  return <output aria-label="当前地址">{pathname}{search}</output>;
}

function mount(context: PageContext) {
  const client = makeQueryClient();
  const onNavigate = vi.fn();
  const node = (current: PageContext) => <QueryClientProvider client={client}><WorkbenchTheme><MemoryRouter>
    <WorkspacePicker context={current} onChange={vi.fn()} /><Location onNavigate={onNavigate} />
  </MemoryRouter></WorkbenchTheme></QueryClientProvider>;
  const rendered = render(node(context));
  return { ...rendered, onNavigate, change: (value: PageContext) => rendered.rerender(node(value)) };
}

async function input() {
  const dialog = await screen.findByRole('dialog', { name: searchName });
  const field = within(dialog).getByRole('combobox');
  await waitFor(() => expect(field).toBeVisible());
  return field;
}

async function finishClose() {
  const dialog = screen.getByRole('dialog', { name: searchName });
  // rc-motion picks the WebKit event when the DOM lacks AnimationEvent.
  await waitFor(() => expect(dialog).toHaveClass('ant-zoom-leave-active'));
  const name = 'AnimationEvent' in window ? 'animationend' : 'webkitAnimationEnd';
  fireEvent(dialog, new Event(name, { bubbles: true }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: searchName })).not.toBeInTheDocument());
}

test('快捷键与顶栏共用快搜，空词只开面板，字面查询保住订单号与导航', async () => {
  const calls = vi.fn(async () => Response.json({ items: [{ kind: 'order', id: '0007 /+_%', label: '0007 /+_%' }] }));
  vi.stubGlobal('fetch', calls);
  mount(pageContext());
  const trigger = screen.getByRole('button', { name: searchName });
  trigger.focus();
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
  const search = await input();
  expect(calls).not.toHaveBeenCalled();
  fireEvent.change(search, { target: { value: '  0007 /+_%  ' } });
  await waitFor(() => expect(screen.getByRole('option', { name: /0007/ })).toBeVisible());
  const [url, request] = calls.mock.calls[0] as unknown as [string, RequestInit];
  const target = new URL(url, 'http://localhost');
  expect(target.pathname).toBe('/api/v1/workspaces/1/quick-search');
  expect([...target.searchParams]).toEqual([['q', '0007 /+_%']]);
  expect(new Headers(request.headers).get('X-Workspace-Id')).toBe('1');
  fireEvent.keyDown(search, { key: 'Enter' });
  expect(await screen.findByText('/analysis/overview?sales_order_no=0007+%2F%2B_%25&workspace=1')).toBeVisible();
  await finishClose();
  await waitFor(() => expect(trigger).toHaveFocus());
  fireEvent.click(trigger);
  expect(await input()).toHaveValue('');
});

test('普通角色没有管理入口，FDE 无空间可提交，冻结载荷不重复发送，冲突可见', async () => {
  const calls = vi.fn(async () => Response.json({ detail: '工作空间编码已存在' }, { status: 409 }));
  vi.stubGlobal('fetch', calls);
  const { change } = mount(pageContext());
  expect(screen.queryByRole('button', { name: manageName })).not.toBeInTheDocument();
  expect(screen.queryByText(createName)).not.toBeInTheDocument();
  const admin = pageContext({ admin: true, space: { id: 0, name: '', code: '' } });
  change(admin);
  fireEvent.click(screen.getByRole('button', { name: manageName }));
  const create = await screen.findByRole('button', { name: createName });
  act(() => { fireEvent.click(create); fireEvent.click(create); });
  expect(await screen.findByText(/工作空间编码已存在/)).toBeVisible();
  expect(calls).toHaveBeenCalledTimes(1);
  const [url, request] = calls.mock.calls[0] as unknown as [string, RequestInit];
  expect(url).toBe('/api/v1/workspaces/sandbox/otc');
  expect(request.method).toBe('POST');
  expect(JSON.parse(String(request.body))).toEqual({ code: expect.stringMatching(/^[a-z0-9][a-z0-9_-]{0,59}$/) });
  expect(new Headers(request.headers).get('X-Workspace-Id')).toBeNull();
  expect(admin.onWorkspaceCreated).not.toHaveBeenCalled();
});

test('旧查询晚到、拒绝与无效空间不能还原旧结果', async () => {
  let oldRequest: ((value: Response) => void) | undefined;
  const fetch = vi.fn((url: string) => {
    const term = new URL(url, 'http://localhost').searchParams.get('q');
    if (term === '上一个查询') return new Promise<Response>((resolve) => { oldRequest = resolve; });
    if (term === '已撤权') return Promise.resolve(Response.json({ detail: '拒绝' }, { status: 403 }));
    return Promise.resolve(Response.json({ items: [{ kind: 'order', id: '009', label: '仅当前授权记录' }] }));
  });
  vi.stubGlobal('fetch', fetch);
  const context = pageContext();
  const { change } = mount(context);
  fireEvent.click(screen.getByRole('button', { name: searchName }));
  const search = await input();
  fireEvent.change(search, { target: { value: '上一个查询' } });
  await waitFor(() => expect(oldRequest).toBeDefined());
  fireEvent.change(search, { target: { value: '现在的查询' } });
  await waitFor(() => expect(screen.getByRole('option', { name: /仅当前授权记录/ })).toBeVisible());
  await act(async () => { oldRequest?.(Response.json({ items: [{ kind: 'order', id: 'old', label: '旧记录' }] })); });
  expect(screen.queryByText('旧记录')).not.toBeInTheDocument();
  fireEvent.change(search, { target: { value: '已撤权' } });
  expect(screen.queryByText('仅当前授权记录')).not.toBeInTheDocument();
  expect(await screen.findByText('当前账号无权查询此工作空间')).toBeVisible();
  const requestCount = fetch.mock.calls.length;
  change({ ...context, workspace: undefined, wrongWorkspace: true });
  fireEvent.click(screen.getByRole('button', { name: searchName }));
  fireEvent.change(await input(), { target: { value: '仅当前授权记录' } });
  expect(await screen.findByText('无法访问链接指定的工作空间')).toBeVisible();
  expect(screen.queryAllByRole('option')).toHaveLength(0);
  expect(fetch).toHaveBeenCalledTimes(requestCount);
});

test('FDE 在两个有权空间搜索同号合同与资料，选择结果绑定所在空间及精确标识', async () => {
  const fetch = vi.fn(async (url: string) => {
    const space = new URL(url, 'http://localhost').pathname.split('/')[4];
    return Response.json({ items: [
      { kind: 'contract', id: space === '2' ? 'ref+ /_00' : 'ref-old', label: '合同 +/_ 合成编号' },
      { kind: 'document', id: '62', label: '授权资料.pdf' },
    ] });
  });
  vi.stubGlobal('fetch', fetch);
  const { onNavigate, change } = mount(pageContext({ admin: true }));
  fireEvent.click(screen.getByRole('button', { name: searchName }));
  fireEvent.change(await input(), { target: { value: '合成' } });
  await waitFor(() => expect(screen.getByRole('option', { name: /合同 \+\// })).toBeVisible());
  fireEvent.keyDown(await input(), { key: 'Escape' });
  await finishClose();
  change(pageContext({ admin: true, space: workspaces[1] }));
  fireEvent.keyDown(window, { key: 'k', metaKey: true });
  let search = await input();
  fireEvent.change(search, { target: { value: '合成' } });
  await waitFor(() => expect(screen.getByRole('option', { name: /授权资料/ })).toBeVisible());
  fireEvent.keyDown(search, { key: 'ArrowDown' });
  expect(screen.getByRole('option', { name: /授权资料/ })).toHaveAttribute('aria-selected', 'true');
  act(() => {
    fireEvent.keyDown(search, { key: 'Enter' });
    fireEvent.keyDown(search, { key: 'Enter', repeat: true });
  });
  expect(await screen.findByText('/knowledge/library/62?workspace=2')).toBeVisible();
  expect(onNavigate.mock.calls).toEqual([['/'], ['/knowledge/library/62?workspace=2']]);
  await finishClose();
  fireEvent.click(screen.getByRole('button', { name: searchName }));
  search = await input();
  expect(search).toHaveValue('');
  fireEvent.change(search, { target: { value: '合成' } });
  await waitFor(() => {
    const contract = screen.getByRole('option', { name: /合同 \+\// });
    expect(contract).toBeVisible();
    expect(contract).toHaveAttribute('aria-selected', 'true');
  });
  fireEvent.keyDown(search, { key: 'Enter' });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/workspaces/1/quick-search?q=%E5%90%88%E6%88%90',
    '/api/v1/workspaces/2/quick-search?q=%E5%90%88%E6%88%90',
    '/api/v1/workspaces/2/quick-search?q=%E5%90%88%E6%88%90',
  ]);
  await waitFor(() => {
    const current = new URL(screen.getByLabelText('当前地址').textContent!, 'http://localhost');
    expect(current.pathname).toBe('/knowledge/contracts');
    expect([...current.searchParams]).toEqual([['contract_no', '合同 +/_ 合成编号'], ['record_id', 'ref+ /_00'], ['workspace', '2']]);
  });
  expect(onNavigate).toHaveBeenCalledTimes(3);
});

test('FDE 在两个有权空间点击同号订单，各自绑定深链空间及订单号', async () => {
  const orderNo = '0007 /+_%';
  const fetch = vi.fn(async () => Response.json({ items: [{ kind: 'order', id: orderNo, label: orderNo }] }));
  vi.stubGlobal('fetch', fetch);
  const { change } = mount(pageContext({ admin: true }));
  for (const workspace of [workspaces[1], workspaces[0]]) {
    change(pageContext({ admin: true, space: workspace }));
    fireEvent.click(screen.getByRole('button', { name: searchName }));
    fireEvent.change(await input(), { target: { value: orderNo } });
    const order = await screen.findByRole('option', { name: /0007/ });
    fireEvent.click(order);
    const current = new URL(screen.getByLabelText('当前地址').textContent!, 'http://localhost');
    expect(current.pathname).toBe('/analysis/overview');
    expect([...current.searchParams]).toEqual([['sales_order_no', orderNo], ['workspace', String(workspace.id)]]);
    await finishClose();
  }
  expect(fetch.mock.calls).toHaveLength(2);
});

test.each([
  { group: '订单', kind: 'order', path: '/analysis/overview', params: { sales_order_no: '同号-007' } },
  { group: '合同', kind: 'contract', path: '/knowledge/contracts', params: { contract_no: '同号-007' } },
  { group: '资料', kind: 'document', path: '/knowledge/library', params: {} },
])('普通角色快搜$group绑定查询企业，复用到另一企业拒绝且零业务读', async ({ group, kind, path, params }) => {
  for (const [source, other] of [workspaces, [...workspaces].reverse()]) {
    const recordId = kind === 'order' ? '同号-007' : String(60 + source.id);
    const fetchSearch = vi.fn(async () => Response.json({
      items: [{ kind, id: recordId, label: '同号-007' }],
    }));
    vi.stubGlobal('fetch', fetchSearch);
    const picker = mount(pageContext({ space: source }));
    expect(screen.queryByRole('combobox', { name: '企业工作空间' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: manageName })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: searchName }));
    fireEvent.change(await input(), { target: { value: '同号-007' } });
    const result = await screen.findByRole('option', { name: new RegExp(`^同号-007\\s*${group}$`) });
    fireEvent.click(result);
    expect(fetchSearch.mock.calls).toHaveLength(1);
    const [url, init] = fetchSearch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`/api/v1/workspaces/${source.id}/quick-search?q=${encodeURIComponent('同号-007')}`);
    expect(new Headers(init.headers).get('X-Workspace-Id')).toBe(String(source.id));
    const address = screen.getByLabelText('当前地址').textContent!;
    const target = new URL(address, 'http://localhost');
    expect(target.pathname).toBe(kind === 'document' ? `${path}/${recordId}` : path);
    expect.soft(Object.fromEntries(target.searchParams)).toEqual({
      ...params, ...(kind === 'contract' ? { record_id: recordId } : {}), workspace: String(source.id),
    });
    picker.unmount();

    const receiverContext = pageContext({ space: other });
    const businessReads = vi.fn();
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const endpoint = String(input);
      if (endpoint === '/api/v1/auth/me') {
        return Response.json({ ...receiverContext.profile, user_id: 10 + other.id });
      }
      if (endpoint === '/api/v1/workspaces') return Response.json([other]);
      businessReads(endpoint);
      return Response.json({ detail: '未预期的业务读取' }, { status: 404 });
    }));
    sessionStorage.setItem('makb.session', receiverContext.token);
    const receiver = render(<MemoryRouter initialEntries={[address]}><App /></MemoryRouter>);
    const denied = /403 · 无法访问链接指定的企业工作空间/;
    await waitFor(() => expect(Boolean(screen.queryByText(denied)) || businessReads.mock.calls.length > 0).toBe(true));
    expect.soft(screen.queryByText(denied)).toBeVisible();
    expect.soft(businessReads).not.toHaveBeenCalled();
    expect(screen.queryByRole('combobox', { name: '企业工作空间' })).not.toBeInTheDocument();
    receiver.unmount();
  }
});

test('关闭、切换空间与会话取消都隔离仍在进行的查询', async () => {
  const requests: { signal: AbortSignal; finish: (response: Response) => void }[] = [];
  vi.stubGlobal('fetch', vi.fn((_url: string, { signal }: RequestInit) => new Promise<Response>((finish) => {
    requests.push({ signal: signal as AbortSignal, finish });
  })));
  const controller = new AbortController();
  const { change } = mount(pageContext({ admin: true }));
  async function search(keyword: string, count: number) {
    fireEvent.click(screen.getByRole('button', { name: searchName }));
    const field = await input();
    fireEvent.change(field, { target: { value: keyword } });
    await waitFor(() => expect(requests).toHaveLength(count));
    return field;
  }

  const first = await search('关闭时未完成', 1);
  fireEvent.keyDown(first, { key: 'Escape' });
  expect(requests[0].signal.aborted).toBe(true);
  await search('换空间时未完成', 2);
  change(pageContext({ admin: true, space: workspaces[1], signal: controller.signal }));
  expect(requests[1].signal.aborted).toBe(true);

  await search('退出时未完成', 3);
  await act(async () => {
    controller.abort();
    for (const request of requests) {
      request.finish(Response.json({ items: [{ kind: 'order', id: 'expired', label: '上一权限域订单' }] }));
    }
  });
  expect(requests[2].signal.aborted).toBe(true);
  expect(screen.queryByText('上一权限域订单')).not.toBeInTheDocument();
  await finishClose();
});

test('创建成功只转交工作空间字段，权限缩小时丢弃晚到响应', async () => {
  const success = { id: 8, code: 'fixture-created', name: '合成工作空间' };
  let complete: ((result: Response) => void) | undefined;
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { complete = resolve; }));
  vi.stubGlobal('fetch', fetch);
  const admin = pageContext({ admin: true });
  const { change } = mount(admin);
  const begin = async () => {
    fireEvent.click(screen.getByRole('button', { name: manageName }));
    fireEvent.click(await screen.findByRole('button', { name: createName }));
    await waitFor(() => expect(complete).toBeDefined());
  };
  await begin();
  await act(async () => { complete?.(Response.json({ workspace: success, accounts: [{ initial_password: 'fake-only' }] })); });
  expect(admin.onWorkspaceCreated).toHaveBeenCalledWith(success);
  expect(screen.queryByText('fake-only')).not.toBeInTheDocument();

  complete = undefined;
  await begin();
  change(pageContext());
  await act(async () => { complete?.(Response.json({ workspace: success })); });
  expect(admin.onWorkspaceCreated).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('button', { name: manageName })).not.toBeInTheDocument();
});
