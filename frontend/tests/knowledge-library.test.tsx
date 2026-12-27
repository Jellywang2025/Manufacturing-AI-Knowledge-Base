import { focusManager, QueryClientProvider } from '@tanstack/react-query';
import { Library } from '../src/features/knowledge/library/Library';
import { createApi } from '../src/lib/api';
import { makeQueryClient } from '../src/lib/use-resource';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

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
