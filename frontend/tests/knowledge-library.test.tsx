import { focusManager, QueryClientProvider } from '@tanstack/react-query';
import { Library } from '../src/features/knowledge/library/Library';
import { createApi } from '../src/lib/api';
import { makeQueryClient } from '../src/lib/use-resource';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, Link, MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { useEffect } from 'react';
import { App } from '../src/app/App';
import { useWorkbenchNavigation, WorkbenchNavigationProvider } from '../src/lib/workbench-navigation';

const spaceName = '生产设备交付';
const filename = '设备验收交接.pdf';
const documentsPath = '/api/v1/knowledge/spaces/11/documents';
const nextDocument = '/knowledge/library/22?space=11&q=交付';

function LibraryAddress() {
  const address = useLocation();
  return <output aria-label="资料地址">{address.pathname}{address.search}</output>;
}

async function openLibrary(documents: object[] = [], remove?: () => Promise<Response>) {
  // 固定会话和资料记录只供界面渲染，资料权限由后端真实应用的契约测试验证。
  const fetcher = vi.fn(async (path: string, request?: RequestInit) => {
    switch (path.startsWith(`${documentsPath}?`) ? documentsPath : path) {
      case '/api/v1/auth/me':
        return Response.json({
          user_id: 17, workspace_id: 1, is_fde_admin: false, username: '设备经办人',
          permissions: ['knowledge:read', 'knowledge:upload', 'knowledge:download', ...(remove ? ['knowledge:manage'] : [])],
          role_ids: [1], role_names: ['设备经办人'], dept_id: 2, dept_descendants: [],
        });
      case '/api/v1/workspaces':
        return Response.json([{ id: 1, code: 'factory-a', name: '资料权限验收厂' }]);
      case '/api/v1/system/depts':
        return Response.json([{ id: 2, name: '设备部', parent_id: null, ancestors: '0' }]);
      case '/api/v1/system/users':
        return Response.json([{ id: 17, username: '设备经办人', dept_id: 2, role_ids: [1] }]);
      case '/api/v1/knowledge/spaces':
        return Response.json([{ id: 11, name: spaceName }]);
      case documentsPath:
        return Response.json(documents, { headers: { 'X-Total-Count': String(documents.length) } });
      case '/api/v1/knowledge/documents/21':
        if (remove && request?.method === 'DELETE') return remove();
        return Response.json(documents[0]);
      case '/api/v1/knowledge/documents/22':
        return Response.json(documents[1]);
      default:
        throw new Error(`企业资料库测试收到未预期的请求 ${path}`);
    }
  });
  vi.stubGlobal('fetch', fetcher);
  sessionStorage.setItem('makb.session', 'library-fixture-session');
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App />
    {remove && <><Link to={nextDocument}>打开后续资料</Link><LibraryAddress /></>}
  </MemoryRouter>);
  const user = userEvent.setup();
  await user.click(await screen.findByRole('link', { name: '企业资料库' }));
  expect(await screen.findByRole('heading', { name: '企业资料库', level: 1 })).toBeVisible();
  return { user, fetcher };
}

async function openUpload() {
  const { user } = await openLibrary();
  const upload = await within(screen.getByRole('main')).findByRole('button', {
    name: /上传(文件|资料|文档)/,
  });
  await user.click(upload);
}

test('AC-03 普通员工上传时明示并默认勾选本人可读', async () => {
  await openUpload();
  const selfRead = await screen.findByRole('checkbox', { name: /(本人|自己).*(可读|阅读)/ });
  expect(selfRead).toBeVisible();
  expect(selfRead).toBeChecked();
});

test('AC-03 上传界面用业务名称提供四种文件授权范围', async () => {
  await openUpload();
  for (const label of ['全公司', '按部门', '指定个人', '组合']) {
    expect(await screen.findByText(new RegExp(`^${label}(?:$|[（(])`))).toBeInTheDocument();
  }
});

test('AC-04 资料库对有效状态或版本不明的可读文件醒目标明取材限制', async () => {
  const { user } = await openLibrary([{
    id: 21, filename, version: null, status: 'UNKNOWN',
    can_read: true, can_download: true, excluded_from_formal_qa: true,
  }]);
  const main = within(screen.getByRole('main'));
  const entry = await main.findByText(filename);
  if (!screen.queryByText('未作为正式问答依据')) await user.click(entry);
  expect(await screen.findByText('未作为正式问答依据')).toBeVisible();
});

test('删除资料回执晚于导航时保留后续资料和筛选条件', async () => {
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  const base = { version: '1', status: 'ACTIVE', can_read: true, can_manage: true, space_id: 11 };
  const { user, fetcher } = await openLibrary([
    { ...base, id: 21, filename }, { ...base, id: 22, filename: '交付清单.docx' },
  ], () => pending);
  await user.click(await screen.findByRole('link', { name: filename }));
  await user.click(await screen.findByRole('button', { name: '资料管理' }));
  await user.click(await screen.findByRole('menuitem', { name: '删除资料' }));
  await user.click(within(await screen.findByRole('dialog', { name: '删除资料' })).getByRole('button', { name: '确认删除' }));
  await waitFor(() => expect(fetcher.mock.calls.some(([path, request]) =>
    path === '/api/v1/knowledge/documents/21' && request?.method === 'DELETE')).toBe(true));
  fireEvent.click(screen.getByText('打开后续资料'));
  expect(await screen.findByRole('heading', { name: '交付清单.docx' })).toBeVisible();
  await act(async () => finish(new Response(null, { status: 204 })));
  expect(screen.getByLabelText('资料地址')).toHaveTextContent(nextDocument);
  expect(screen.getByRole('heading', { name: '交付清单.docx' })).toBeVisible();
  expect(screen.queryByText('资料已删除', { exact: true })).not.toBeInTheDocument();
});

const mutationCases = [
  { kind: '删除', action: '删除资料', confirm: '确认删除', notice: '资料已删除', target: '/knowledge/library' },
  { kind: '换版', action: '上传新版本', confirm: '确认换版', notice: '新版本已上传', target: '/knowledge/library/22' },
] as const;
const filteredLibrary = '?space=11&q=%E4%BA%A4%E4%BB%98&status=ACTIVE&p=1&size=20';
const oldDetailPath = '/api/v1/knowledge/documents/21';
const newDetailPath = '/api/v1/knowledge/documents/22';
const newFilename = '新版交付.pdf';

function libraryReply<T>() {
  let finish!: (value: T) => void;
  const pending = new Promise<T>((resolve) => { finish = resolve; });
  return { finish, pending };
}

type TestNavigationGuard = { active: boolean; stopped: number };
type LibraryReadStage = 'target' | 'back' | 'forward' | 'reopen';

function LibraryTestGuard({ guard }: { guard?: TestNavigationGuard }) {
  const { register } = useWorkbenchNavigation();
  useEffect(() => {
    if (!guard) return;
    return register({ active: () => guard.active, request: (_proceed, stay) => { guard.stopped += 1; stay?.(); } });
  }, [guard, register]);
  return null;
}

function openLibraryMutation(operation: typeof mutationCases[number], {
  initialEntries = ['/knowledge/library/21' + filteredLibrary], guard, switchWorkspace = false,
}: { initialEntries?: string[]; guard?: TestNavigationGuard; switchWorkspace?: boolean } = {}) {
  const mutation = libraryReply<Response>();
  const listReady = libraryReply<void>();
  const detailReady = libraryReply<void>();
  const fixture = { status: 'ACTIVE', can_read: true, can_manage: true, space_id: 11 };
  const original = { ...fixture, id: 21, version: '1', filename };
  const replacement = { ...fixture, id: 22, version: '2', filename: newFilename };
  const survivor = { ...fixture, id: 23, version: '1', filename: '最新交付清单.pdf' };
  const list = (rows: object[]) => Response.json(rows, { headers: { 'X-Total-Count': String(rows.length) } });
  const currentRows = operation.kind === '删除' ? [survivor] : [replacement, survivor];
  const events: string[] = [];
  const reads: { stage: LibraryReadStage; kind: 'list' | 'detail'; response: Response; bodyUsedAtReturn: boolean }[] = [];
  let readStage: LibraryReadStage = 'target';
  let published = false;
  async function targetRead(kind: 'list' | 'detail') {
    const stage = readStage;
    await (kind === 'list' ? listReady.pending : detailReady.pending);
    // 就绪信号可以复用，每次 HTTP 读取都需要独立的响应正文。
    const response = kind === 'list' ? list(currentRows) : Response.json(replacement);
    reads.push({ stage, kind, response, bodyUsedAtReturn: response.bodyUsed });
    return response;
  }
  const fetcher = vi.fn(async (path: string, request?: RequestInit) => {
    if (path === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 1, is_fde_admin: switchWorkspace, username: '合成经办人',
      permissions: ['knowledge:read', 'knowledge:upload', 'knowledge:manage'], role_ids: [1],
      role_names: ['设备经办人'], dept_id: 2, dept_descendants: [],
    });
    if (path === '/api/v1/workspaces') return Response.json([{ id: 1, code: 'factory-a', name: '资料验收厂' },
      ...(switchWorkspace ? [{ id: 2, code: 'factory-b', name: '第二资料验收厂' }] : [])]);
    if (path === '/api/v1/knowledge/spaces') return Response.json([{ id: 11, name: spaceName }]);
    if (path === '/api/v1/system/depts') return Response.json([]);
    if (path === '/api/v1/system/users') return Response.json([]);
    if ((path === oldDetailPath && request?.method === 'DELETE') || (path === `${oldDetailPath}/versions` && request?.method === 'POST')) {
      events.push('写入发出');
      return mutation.pending;
    }
    if (path === oldDetailPath && request?.method === 'GET') {
      if (new Headers(request.headers).get('X-Workspace-Id') === '2') return Response.json({ ...original, filename: '另一空间资料.pdf' });
      events.push(published ? '旧详情回执后重读' : '原详情');
      return published && operation.kind === '删除' ? Response.json({ detail: '资料不存在' }, { status: 404 }) : Response.json(original);
    }
    if (path === newDetailPath && request?.method === 'GET' && published) {
      events.push('新详情刷新');
      return targetRead('detail');
    }
    if (path.startsWith(`${documentsPath}?`)) {
      events.push(published ? '目标列表刷新' : '原列表');
      return published ? targetRead('list') : list([original]);
    }
    throw new Error(`资料路由验收收到未预期的请求 ${path}`);
  });
  vi.stubGlobal('fetch', fetcher);
  sessionStorage.setItem('makb.session', 'library-navigation-fixture');
  const mountRouter = (entries: string[]) => createMemoryRouter([{
    path: '*', element: <WorkbenchNavigationProvider><App /><LibraryAddress /><LibraryTestGuard guard={guard} /></WorkbenchNavigationProvider>,
  }], { initialEntries: entries });
  const router = mountRouter(initialEntries);
  const ui = render(<RouterProvider router={router} />);
  return {
    router, events, user: userEvent.setup(),
    setReadStage(stage: LibraryReadStage) { readStage = stage; },
    readEvidence() {
      return {
        writeCount: events.filter((event) => event === '写入发出').length,
        distinctResponses: new Set(reads.map(({ response }) => response)).size,
        reads: reads.map(({ stage, kind, response, bodyUsedAtReturn }) => ({
          stage, kind, bodyUsedAtReturn, bodyUsedAfterRead: response.bodyUsed,
        })),
      };
    },
    reopen(path: string) {
      ui.unmount();
      router.dispose();
      render(<RouterProvider router={mountRouter([path])} />);
    },
    confirmSuccess() {
      published = true;
      events.push('写入成功回执');
      mutation.finish(operation.kind === '删除' ? new Response(null, { status: 204 }) : Response.json({ id: 22 }, { status: 201 }));
    },
    confirmFailure() { mutation.finish(Response.json({ detail: '修改未执行' }, { status: 503 })); },
    refreshDestination() {
      listReady.finish();
      detailReady.finish();
    },
  };
}

async function submitLibraryMutation(user: ReturnType<typeof userEvent.setup>, operation: typeof mutationCases[number]) {
  await user.click(await screen.findByRole('button', { name: '资料管理' }));
  await user.click(await screen.findByRole('menuitem', { name: operation.action }));
  const form = within(await screen.findByRole('dialog', { name: operation.action }));
  const submit = form.getByRole('button', { name: operation.confirm });
  if (operation.kind === '换版') {
    const input = form.getByLabelText<HTMLInputElement>('选择新文件');
    const file = new File(['synthetic version'], newFilename, { type: 'application/pdf' });
    await user.upload(input, file);
    expect(input.files?.[0]).toBe(file);
    await user.type(form.getByLabelText('新版本号'), '2');
    // jsdom 的表单序列化不读取 user-event 放进文件控件的选择，实际上传由 Chrome 覆盖。
    const NativeFormData = FormData;
    vi.stubGlobal('FormData', class extends NativeFormData {
      constructor(form?: HTMLFormElement) {
        super(form);
        const selected = input.files?.[0];
        if (form && form === input.form && selected) this.set(input.name, selected);
      }
    });
    try { fireEvent.submit(submit.closest('form')!); }
    finally { vi.stubGlobal('FormData', NativeFormData); }
  } else {
    await user.click(submit);
  }
}

test.for(mutationCases)('资料$kind跨路由重挂后保留提示，目标刷新时不重新读取旧详情', async (operation, { annotate }) => {
  const historyTarget = operation.target + '?space=11&q=历史';
  const destination = operation.target + filteredLibrary;
  const fixture = openLibraryMutation(operation, { initialEntries: [historyTarget, '/knowledge/library/21' + filteredLibrary] });
  const commits: { stage: LibraryReadStage; exactDestination: boolean; successNotice: boolean }[] = [];
  function recordCommit(stage: LibraryReadStage, path: string) {
    const exactDestination = screen.getByLabelText('资料地址').textContent === path;
    const successNotice = screen.queryByText(operation.notice, { exact: true }) !== null;
    commits.push({ stage, exactDestination, successNotice });
    expect(exactDestination).toBe(true);
  }

  try {
    await submitLibraryMutation(fixture.user, operation);
    await waitFor(() => expect(fixture.events).toContain('写入发出'));
    await act(async () => fixture.confirmSuccess());
    await waitFor(() => expect(screen.getByLabelText('资料地址')).toHaveTextContent(destination));
    await waitFor(() => expect(fixture.events).toContain('目标列表刷新'));
    if (operation.kind === '换版') await waitFor(() => expect(fixture.events).toContain('新详情刷新'));
    await act(async () => fixture.refreshDestination());
    expect(await screen.findByRole('link', { name: '最新交付清单.pdf' })).toBeVisible();
    if (operation.kind === '换版') expect(await screen.findByRole('heading', { name: newFilename })).toBeVisible();
    else expect(screen.queryByRole('dialog', { name: '资料详情' })).not.toBeInTheDocument();
    expect({ events: fixture.events, notice: screen.queryByText(operation.notice, { exact: true }) !== null }).toMatchObject({
      events: expect.not.arrayContaining(['旧详情回执后重读']), notice: true,
    });
    expect(screen.getByText(operation.notice, { exact: true })).toBeVisible();
    recordCommit('target', destination);

    fixture.setReadStage('back');
    await act(async () => fixture.router.navigate(-1));
    recordCommit('back', historyTarget);
    expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();

    fixture.setReadStage('forward');
    await act(async () => fixture.router.navigate(1));
    expect(screen.getByLabelText('资料地址')).toHaveTextContent(destination);
    recordCommit('forward', destination);
    expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();

    fixture.setReadStage('reopen');
    fixture.reopen(destination);
    expect(await screen.findByRole('link', { name: '最新交付清单.pdf' })).toBeVisible();
    recordCommit('reopen', destination);
    expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();

    const evidence = fixture.readEvidence();
    expect(evidence.writeCount).toBe(1);
    expect(evidence.distinctResponses).toBe(evidence.reads.length);
    expect(evidence.reads.filter(({ kind }) => kind === 'list').map(({ stage }) => stage)).toEqual(
      expect.arrayContaining(['target', 'back', 'forward', 'reopen']),
    );
    if (operation.kind === '换版') expect(evidence.reads.filter(({ kind }) => kind === 'detail').map(({ stage }) => stage))
      .toEqual(expect.arrayContaining(['target', 'reopen']));
    expect(evidence.reads.every(({ bodyUsedAtReturn, bodyUsedAfterRead }) => !bodyUsedAtReturn && bodyUsedAfterRead)).toBe(true);
  } finally {
    await annotate(JSON.stringify({ commits, ...fixture.readEvidence() }), '资料路由与独立响应');
  }
});

test('资料删除失败保留原详情，之后进入列表也无成功提示', async () => {
  const operation = mutationCases[0];
  const fixture = openLibraryMutation(operation);
  await submitLibraryMutation(fixture.user, operation);
  await waitFor(() => expect(fixture.events).toContain('写入发出'));
  await act(async () => fixture.confirmFailure());
  expect(await screen.findByText('修改未执行')).toBeVisible();
  expect(screen.getByLabelText('资料地址')).toHaveTextContent('/knowledge/library/21' + filteredLibrary);
  await act(async () => fixture.router.navigate('/knowledge/library' + filteredLibrary));
  expect(await screen.findByRole('link', { name: filename })).toBeVisible();
  expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();
});

test('后退留在同一资料空间的过滤列表，已删除资料在晚到的 204 后重新读取', async () => {
  const operation = mutationCases[0];
  const destination = '/knowledge/library' + filteredLibrary;
  const fixture = openLibraryMutation(operation, { initialEntries: [destination, '/knowledge/library/21?space=11'] });
  await submitLibraryMutation(fixture.user, operation);
  await waitFor(() => expect(fixture.events).toContain('写入发出'));
  const readsBeforeBack = fixture.events.filter((event) => event === '原列表').length;
  await act(async () => fixture.router.navigate(-1));
  expect(screen.getByLabelText('资料地址').textContent).toBe(destination);
  expect(await screen.findByRole('link', { name: filename })).toBeVisible();
  expect(fixture.events.filter((event) => event === '原列表')).toHaveLength(readsBeforeBack + 1);

  await act(async () => fixture.confirmSuccess());
  await act(async () => fixture.refreshDestination());
  expect(await screen.findByRole('link', { name: '最新交付清单.pdf' })).toBeVisible();
  expect(fixture.events.slice(fixture.events.indexOf('写入成功回执') + 1)).toContain('目标列表刷新');
  expect(screen.queryByRole('link', { name: filename })).not.toBeInTheDocument();
  expect(screen.getByLabelText('资料地址').textContent).toBe(destination);
  expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();
});

test('删除后的目标导航被取消，随后主动到达不显示旧提示', async () => {
  const operation = mutationCases[0];
  const guard = { active: true, stopped: 0 };
  const fixture = openLibraryMutation(operation, { guard });
  await submitLibraryMutation(fixture.user, operation);
  await waitFor(() => expect(fixture.events).toContain('写入发出'));
  await act(async () => fixture.confirmSuccess());
  await waitFor(() => expect(guard.stopped).toBe(1));
  expect(screen.getByLabelText('资料地址')).toHaveTextContent('/knowledge/library/21' + filteredLibrary);
  guard.active = false;
  await act(async () => fixture.router.navigate('/knowledge/library' + filteredLibrary, { replace: true }));
  await act(async () => fixture.refreshDestination());
  expect(await screen.findByRole('link', { name: '最新交付清单.pdf' })).toBeVisible();
  expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();
});

test('换空间后旧资料删除回执不改地址、不显示提示', async () => {
  const operation = mutationCases[0];
  const original = '/knowledge/library/21' + filteredLibrary + '&workspace=1';
  const current = '/knowledge/library/21' + filteredLibrary + '&workspace=2';
  const fixture = openLibraryMutation(operation, { initialEntries: [original], switchWorkspace: true });
  await submitLibraryMutation(fixture.user, operation);
  await waitFor(() => expect(fixture.events).toContain('写入发出'));
  await act(async () => fixture.router.navigate(current));
  expect(await screen.findByRole('heading', { name: '另一空间资料.pdf' })).toBeVisible();
  await act(async () => fixture.confirmSuccess());
  expect(screen.getByLabelText('资料地址')).toHaveTextContent(current);
  expect(screen.getByRole('heading', { name: '另一空间资料.pdf' })).toBeVisible();
  expect(screen.queryByText(operation.notice, { exact: true })).not.toBeInTheDocument();
});

test.each(['已展示旧图', '迟到旧预览'])('1328 资料详情 200 降权清除%s并以当前页重取受控图，未交付旧下载', async (scenario) => {
  const detailPath = '/api/v1/knowledge/documents/21';
  const pending = <T,>() => {
    let finish!: (value: T) => void;
    const promise = new Promise<T>((resolve) => { finish = resolve; });
    return { promise, finish };
  };
  const oldPage = pending<Blob>();
  const oldFile = pending<Blob>();
  const restricted = pending<Blob>();
  const answer = (body: Promise<Blob>) => {
    const response = new Response(null, { headers: { 'X-Page-Count': '2' } });
    vi.spyOn(response, 'blob').mockReturnValue(body);
    return response;
  };
  const createURL = vi.fn().mockReturnValueOnce('blob:old-one').mockReturnValueOnce(
    scenario === '已展示旧图' ? 'blob:old-two' : 'blob:restricted-two',
  ).mockReturnValue('blob:restricted-two');
  const revokeURL = vi.fn();
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: createURL, revokeObjectURL: revokeURL }));
  const anchor = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  let allowed = true;
  const previews: { page: number; allowed: boolean; signal?: AbortSignal | null }[] = [];
  let downloadSignal: AbortSignal | null | undefined;
  vi.stubGlobal('fetch', vi.fn(async (path: string, request?: RequestInit) => {
    const record = { id: 21, filename, version: '1', status: 'ACTIVE', can_read: true,
      can_download: allowed, allow_download: allowed, space_id: 11 };
    if (path === '/api/v1/knowledge/spaces') return Response.json([{ id: 11, name: spaceName }]);
    if (path.startsWith(documentsPath + '?')) return Response.json([record], { headers: { 'X-Total-Count': '1' } });
    if (path === detailPath) return Response.json(record);
    if (path === detailPath + '/download') { downloadSignal = request?.signal; return answer(oldFile.promise); }
    if (path.startsWith(detailPath + '/preview?')) {
      const page = Number(new URL(path, 'http://localhost').searchParams.get('page'));
      previews.push({ page, allowed, signal: request?.signal });
      return answer(!allowed ? restricted.promise : page === 2 ? oldPage.promise : Promise.resolve(new Blob(['page one'])));
    }
    throw new Error(path);
  }));
  const user = userEvent.setup();
  const logout = vi.fn();
  try {
    focusManager.setFocused(false);
    render(<WorkbenchTheme><QueryClientProvider client={makeQueryClient()}><MemoryRouter initialEntries={['/knowledge/library/21?space=11']}>
      <Routes><Route path="/knowledge/library/:documentId" element={<Library api={createApi('synthetic-credential', 1)} token="synthetic-credential" logout={logout}
        workspace={{ id: 1, code: 'synthetic', name: '合成验收空间' }}
        profile={{ workspace_id: 1, user_id: 17, username: '合成读者', is_fde_admin: false,
          role_ids: [], dept_id: 2, dept_descendants: [], permissions: ['knowledge:read', 'knowledge:download'] }} />} /></Routes>
    </MemoryRouter></QueryClientProvider></WorkbenchTheme>);
    await user.click(await screen.findByRole('button', { name: '在线预览' }));
    expect(await screen.findByRole('img', { name: /第 1 页/ })).toHaveAttribute('src', 'blob:old-one');
    await user.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => expect(previews).toHaveLength(2));
    if (scenario === '已展示旧图') {
      await act(async () => oldPage.finish(new Blob(['previous page two'])));
      expect(await screen.findByRole('img', { name: /第 2 页/ })).toHaveAttribute('src', 'blob:old-two');
    }
    await user.click(screen.getByRole('button', { name: '下载原件' }));
    await waitFor(() => expect(downloadSignal).toBeDefined());
    allowed = false;
    await act(async () => focusManager.setFocused(true));
    expect(await screen.findByText('仅在线带水印预览')).toBeVisible();
    expect(screen.queryByRole('img', { name: /第 2 页/ })).not.toBeInTheDocument();
    await waitFor(() => expect(previews).toHaveLength(3));
    expect(previews[2]).toMatchObject({ page: 2, allowed: false });
    expect(previews[1].signal?.aborted).toBe(true);
    expect(downloadSignal?.aborted).toBe(true);
    if (scenario === '已展示旧图') expect(revokeURL).toHaveBeenCalledWith('blob:old-two');
    await act(async () => {
      oldPage.finish(new Blob(['late stale page']));
      oldFile.finish(new Blob(['late stale download']));
      restricted.finish(new Blob(['new watermark']));
    });
    expect(await screen.findByRole('img', { name: /第 2 页/ })).toHaveAttribute('src', 'blob:restricted-two');
    expect(anchor).not.toHaveBeenCalled();
    expect(screen.queryByText('原件已保存')).not.toBeInTheDocument();
  } finally {
    focusManager.setFocused(undefined);
    anchor.mockRestore();
  }
});
