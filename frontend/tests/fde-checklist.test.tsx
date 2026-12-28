import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider, useLocation } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../src/app/App';
import { WorkbenchNavigationProvider } from '../src/lib/workbench-navigation';
import type { ArchiveAttachment, ArchiveNote, ChecklistItem, ItemStatus, Stage } from '../src/features/fde-checklist/api';
import type { Workspace } from '../src/features/system/types';

const stages = [
  ['target', '借势定靶'], ['extract', '降本取数'], ['quality', '体检与缺口处置'],
  ['mapping', '映射与口径拍板'], ['handover', '验收交付与防烂尾'],
];
const originalTitle = '确认本厂先做的经营问题';
const timestamp = '2026-10-18T06:25:00Z';
const fileName = '访谈留痕.txt';
const quickSearchInput = '搜索订单、合同、资料或页面';

function RouteProbe() {
  return <output aria-label="当前地址">{useLocation().pathname}</output>;
}

function openRoute(path: string, previous?: string | string[]) {
  sessionStorage.setItem('makb.session', 'fixture-session');
  const router = createMemoryRouter([{
    path: '*', element: <WorkbenchNavigationProvider><App /><RouteProbe /></WorkbenchNavigationProvider>,
  }], { initialEntries: [...(typeof previous === 'string' ? [previous] : previous ?? []), path] });
  render(<RouterProvider router={router} />);
  return router;
}

function finishDialogMotion(dialog: HTMLElement) {
  const event = 'AnimationEvent' in window ? 'animationend' : 'webkitAnimationEnd';
  fireEvent(dialog, new Event(event, { bubbles: true }));
}

async function finishDialogClose(dialog: HTMLElement) {
  await waitFor(() => {
    if (dialog.isConnected) {
      expect(dialog).toHaveClass('ant-zoom-leave-active');
      finishDialogMotion(dialog);
    }
    expect(dialog).not.toBeInTheDocument();
  });
}

function fixture(admin: boolean, { populated = false, rejectCompletion = false, beforeNoteSave, secondWorkspace }: {
  populated?: boolean; rejectCompletion?: boolean; beforeNoteSave?: () => Promise<void>;
  secondWorkspace?: Workspace;
} = {}) {
  const workspace = { id: 27, code: 'factory-a', name: '一号工厂' };
  const profile = {
    is_fde_admin: admin, user_id: 5, username: admin ? '实施工程师' : '生产经办人',
    role_names: ['生产'], role_ids: [], workspace_id: admin ? null : workspace.id,
  };
  const item: ChecklistItem = {
    id: 11, stage_code: 'target', stage_name: '借势定靶', title: originalTitle, guide: '请与销售一起核对。',
    tool_path: '/system/organization', status: 'PENDING', completed_by: null,
    completed_by_name: null, completed_at: null, sort_order: 10,
    note_count: 0, attachment_count: 0, deletion_pending: false,
  };
  const note: ArchiveNote = {
    id: 21, item_title: originalTitle, author_name: profile.username, created_by: profile.user_id,
    content: '财务已确认签收口径。', created_at: timestamp, updated_at: null,
  };
  const file: ArchiveAttachment = {
    id: 42, item_title: originalTitle, filename: fileName, size_bytes: 10,
    created_at: timestamp, deletion_pending: false,
  };
  const items: ChecklistItem[] = [item];
  const notes: ArchiveNote[] = populated ? [note] : [];
  const attachments: ArchiveAttachment[] = populated ? [file] : [];
  function totals(records: ChecklistItem[]) {
    const completed = records.filter((entry) => entry.status === 'COMPLETED').length;
    const skipped = records.filter((entry) => entry.status === 'SKIPPED').length;
    const total = records.length;
    let progress = 0;
    if (total > 0) progress = total === skipped ? 100 : Math.round(100 * completed / (total - skipped));
    return { total, completed, skipped, progress };
  }
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input).replace('/api/v1', '');
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    const json = (data: unknown, status = 200) => Response.json(data, { status });
    if (url === '/auth/me') return json(profile);
    if (url === '/workspaces') return json(secondWorkspace ? [workspace, secondWorkspace] : [workspace]);
    const headers = new Headers(init?.headers);
    expect(headers.get('Authorization')).toBe('Bearer fixture-session');
    if (secondWorkspace && headers.get('X-Workspace-Id') === String(secondWorkspace.id)
      && url.startsWith('/system/')) return json([]);
    expect(headers.get('X-Workspace-Id')).toBe('27');

    if (url === '/workspaces/27/quick-search?q=%E7%BB%84%E7%BB%87%E4%B8%8E%E6%9D%83%E9%99%90'
      || url === '/workspaces/27/quick-search?q=%E7%B3%BB%E7%BB%9F%E8%AE%BE%E7%BD%AE') return json({ items: [] });
    if (url === '/fde/checklists') {
      item.note_count = notes.length;
      item.attachment_count = attachments.length;
      const stageSummaries: Stage[] = stages.map(([stage_code, stage_name]) => ({
        stage_code, stage_name, ...totals(items.filter((entry) => entry.stage_code === stage_code)),
      }));
      return json({ items, summary: { ...totals(items), stages: stageSummaries } });
    }
    if (url === '/fde/checklists/items' && method === 'POST') {
      const created: ChecklistItem = {
        ...item, ...body, id: 12, status: 'PENDING', note_count: 0, attachment_count: 0,
        completed_by: null, completed_by_name: null, completed_at: null,
      };
      items.push(created);
      return json(created, 201);
    }
    if (url === '/fde/checklists/items/12') {
      const index = items.findIndex((record) => record.id === 12);
      if (index < 0) return json({ detail: '找不到核对项' }, 404);
      if (method === 'PATCH') {
        Object.assign(items[index], body);
        return json(items[index]);
      }
      items.splice(index, 1);
      return new Response(null, { status: 204 });
    }
    if (url === '/fde/checklists/items/11' && method === 'PATCH') {
      if (rejectCompletion) return json({ detail: '完成状态保存失败' }, 503);
      const status = body.status as ItemStatus;
      item.status = status;
      item.completed_at = status === 'COMPLETED' ? timestamp : null;
      item.completed_by = status === 'COMPLETED' ? profile.user_id : null;
      item.completed_by_name = status === 'COMPLETED' ? profile.username : null;
      return json(item);
    }
    if (url.endsWith('/notes') && url.includes('/items/')) {
      if (method === 'POST') {
        await beforeNoteSave?.();
        notes.push({ ...note, content: body.content });
      }
      return json(method === 'POST' ? notes.at(-1) : notes, method === 'POST' ? 201 : 200);
    }
    if (url === '/fde/checklists/notes/21') {
      const index = notes.findIndex((record) => record.id === 21);
      if (index < 0) return json({ detail: '找不到过程备注' }, 404);
      if (method === 'PATCH') {
        notes[index] = { ...notes[index], content: body.content, updated_at: timestamp };
        return json(notes[index]);
      }
      notes.splice(index, 1);
      return new Response(null, { status: 204 });
    }
    if (url.endsWith('/attachments') && url.includes('/items/')) {
      if (method === 'POST') {
        expect(init?.body).toBeInstanceOf(FormData);
        const uploaded = (init?.body as FormData).get('file') as File;
        expect(uploaded.name).toBe(fileName);
        expect(headers.has('Content-Type')).toBe(false);
        attachments.push({ ...file, size_bytes: uploaded.size });
      }
      return json(method === 'POST' ? attachments.at(-1) : attachments, method === 'POST' ? 201 : 200);
    }
    if (url === '/fde/checklists/attachments/42' && method === 'DELETE') {
      const index = attachments.findIndex((record) => record.id === 42);
      if (index < 0) return json({ detail: '找不到过程附件' }, 404);
      attachments.splice(index, 1);
      return new Response(null, { status: 204 });
    }
    if (url === '/fde/checklists/attachments/42/download') return new Response('访谈留痕');
    if (url === '/fde/archive') return json({ notes, attachments });
    if (url.startsWith('/system/')) return json([]);
    throw new Error(`未预期的测试请求 ${method} ${url}`);
  });
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

describe('FDE 核对表与过程档案', () => {
  it.each([
    { decision: '舍弃', nextBack: -1, oldest: '/system/settings' },
    { decision: '继续编辑', nextBack: -1, oldest: '/system/settings' },
    { decision: '舍弃', nextBack: -2, oldest: '/system/settings' },
    { decision: '舍弃', nextBack: -2, oldest: '/fde/checklists?tab=older' },
    { decision: '继续编辑', nextBack: -2, oldest: '/fde/checklists?tab=older' },
  ])('连续后退确认后选择$decision仍按原意处理（第二次 $nextBack，最早 $oldest）', async ({ decision, nextBack, oldest }) => {
    fixture(true);
    const router = openRoute('/fde/checklists?tab=latest', [oldest, '/system/organization']);
    const originalKey = router.state.location.key;
    await act(async () => { await router.navigate(-1); });
    const firstTargetKey = router.state.location.key;
    expect(firstTargetKey).not.toBe(originalKey);
    await act(async () => { await router.navigate(1); });
    expect(await screen.findByRole('heading', { name: 'FDE 入企治理里程碑核对表', level: 1 })).toBeVisible();
    fireEvent.click(await screen.findByRole('button', { name: originalTitle }));
    const drawer = within(await screen.findByRole('dialog', { name: '核对项留痕' }));
    const note = drawer.getByLabelText('添加过程备注');
    fireEvent.change(note, { target: { value: '连续后退的留痕草稿' } });
    await act(async () => { await router.navigate(-1); });
    const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    await act(async () => { await router.navigate(nextBack); });
    expect(router.state.location.key).toBe(originalKey);
    expect(screen.getAllByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: decision }));
    if (decision === '继续编辑') {
      await waitFor(() => {
        if (title.isConnected) {
          const dialog = title.closest('[role="dialog"]')!;
          expect(dialog).toHaveClass('ant-zoom-leave-active');
          fireEvent(dialog, new Event('webkitAnimationEnd', { bubbles: true }));
        }
        expect(title).not.toBeInTheDocument();
      });
      expect(router.state.location.key).toBe(originalKey);
      expect(router.state.location.search).toBe('?tab=latest');
      expect(note).toHaveValue('连续后退的留痕草稿');
    } else {
      expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
      expect(router.state.historyAction).toBe('POP');
      expect(router.state.location.pathname).toBe('/system/organization');
      expect(router.state.location.key).toBe(firstTargetKey);
      expect(screen.queryByRole('dialog', { name: '核对项留痕' })).not.toBeInTheDocument();
      await act(async () => { await router.navigate(1); });
      expect(router.state.location.key).toBe(originalKey);
      expect(router.state.location.search).toBe('?tab=latest');
    }
  });

  it.each([
    { decision: '继续编辑', retry: '选B', mouse: false, confirmFirst: false, moveFocus: false },
    { decision: '舍弃', retry: 'Escape', mouse: false, confirmFirst: false, moveFocus: false },
    { decision: '舍弃', retry: '选B', mouse: true, confirmFirst: false, moveFocus: false },
    { decision: 'Escape', retry: '选B', mouse: false, confirmFirst: false, moveFocus: false },
    { decision: 'Escape', retry: '选B', mouse: true, confirmFirst: true, moveFocus: false },
    { decision: '继续编辑', retry: '选B', mouse: false, confirmFirst: true, moveFocus: true },
  ])('快搜先确认时，多次后退和快搜重试「$retry」后选择「$decision」仍保护首次意图（鼠标 $mouse，确认先关闭 $confirmFirst，移焦 $moveFocus）', async ({ decision, retry, mouse, confirmFirst, moveFocus }) => {
    const requests = fixture(true);
    const user = userEvent.setup();
    const route = '/fde/checklists';
    const router = openRoute(`${route}?tab=latest`, [`${route}?tab=oldest`, `${route}?tab=previous`]);
    const original = router.state.location;
    const assertOriginalLocation = () => expect(router.state.location).toMatchObject({
      pathname: original.pathname, search: original.search, key: original.key,
    });
    fireEvent.click(await screen.findByRole('button', { name: originalTitle }));
    const draft = await screen.findByLabelText('添加过程备注');
    const drawer = draft.closest<HTMLElement>('[role="dialog"]')!;
    const draftText = '快搜确认期间仍在原历史键的草稿';
    fireEvent.change(draft, { target: { value: draftText } });
    const trigger = screen.getByRole('button', { name: '工作台快搜' });

    await user.click(draft);
    fireEvent.keyDown(draft, { key: 'k', ctrlKey: true });
    const search = await screen.findByRole('combobox', { name: quickSearchInput });
    const searchDialog = search.closest<HTMLElement>('[role="dialog"]')!;
    fireEvent.change(search, { target: { value: '组织与权限' } });
    const option = await screen.findByRole('option', { name: /^组织与权限\s*页面$/ });
    if (mouse) await user.click(option);
    else fireEvent.keyDown(search, { key: 'Enter' });
    const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    const dialog = title.closest<HTMLElement>('[role="dialog"]')!;
    await waitFor(() => {
      if (!dialog.contains(document.activeElement)) finishDialogMotion(dialog);
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    });
    if (!confirmFirst) await finishDialogClose(searchDialog);
    finishDialogMotion(drawer);
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    assertOriginalLocation();
    for (const back of [-1, -2]) {
      await act(async () => { await router.navigate(back); });
      assertOriginalLocation();
      expect(draft).toHaveValue(draftText);
      expect(screen.getAllByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' })).toHaveLength(1);
    }

    const focusBeforeRetry = document.activeElement as HTMLElement;
    expect(dialog).toContainElement(focusBeforeRetry);
    fireEvent.keyDown(document.activeElement!, { key: 'k', ctrlKey: true });
    fireEvent.keyDown(document.activeElement!, { key: 'k', ctrlKey: true, repeat: true });
    fireEvent.keyDown(document.activeElement!, { key: 'k', metaKey: true });
    fireEvent.click(trigger);
    const candidate = screen.queryByRole('combobox', { name: quickSearchInput });
    // Ant Design 保留正在退场的旧输入框，新开的搜索应有新的输入框。
    const reopened = candidate === search ? null : candidate;
    // 若旧版错误重开，完成第二个动作以重现第一次舍弃未导航。
    if (reopened && retry === 'Escape') fireEvent.keyDown(reopened, { key: 'Escape' });
    if (reopened && retry === '选B') {
      fireEvent.change(reopened, { target: { value: '系统设置' } });
      fireEvent.click(await screen.findByRole('option', { name: /^系统设置\s*页面$/ }));
    }
    const focusAfterRetry = document.activeElement;
    assertOriginalLocation();
    expect(screen.getAllByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' })).toHaveLength(1);

    if (decision === 'Escape') fireEvent.keyDown(document.activeElement!, { key: 'Escape', keyCode: 27 });
    else fireEvent.click(within(dialog).getByRole('button', { name: decision }));
    if (decision !== '舍弃') {
      await finishDialogClose(dialog);
      const submit = screen.getByRole('button', { name: '添加备注' });
      if (confirmFirst) {
        expect(searchDialog).toBeInTheDocument();
        expect(draft).not.toHaveFocus();
        if (moveFocus) {
          await user.click(draft);
          await user.tab();
          expect(submit).toHaveFocus();
        }
        await finishDialogClose(searchDialog);
      }
      assertOriginalLocation();
      expect(draft).toBeVisible();
      expect(draft).toHaveValue(draftText);
      await waitFor(() => expect(moveFocus ? submit : draft).toHaveFocus());
      if (moveFocus) await user.click(draft);
      fireEvent.keyDown(draft, { key: 'k', ctrlKey: true });
      const nextSearch = await screen.findByRole('combobox', { name: quickSearchInput });
      const nextDialog = nextSearch.closest<HTMLElement>('[role="dialog"]')!;
      await waitFor(() => {
        if (document.activeElement !== nextSearch) finishDialogMotion(nextDialog);
        expect(nextSearch).toHaveFocus();
      });
      fireEvent.keyDown(nextSearch, { key: 'Escape' });
      await finishDialogClose(nextDialog);
      await waitFor(() => expect(draft).toHaveFocus());
    } else {
      expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
      expect(router.state.historyAction).toBe('PUSH');
      expect(router.state.location).toMatchObject({ pathname: '/system/organization', search: '' });
      const targetKey = router.state.location.key;
      expect(targetKey).not.toBe(original.key);
      expect(draft).not.toBeInTheDocument();
      await act(async () => { await router.navigate(-1); });
      assertOriginalLocation();
      fireEvent.click(await screen.findByRole('button', { name: originalTitle }));
      expect(await screen.findByLabelText('添加过程备注')).toHaveValue('');
    }
    expect(reopened).toBeNull();
    expect(focusAfterRetry).toBe(focusBeforeRetry);
    expect(requests.mock.calls.some(([url, init]) =>
      String(url).endsWith('/items/11/notes') && init?.method === 'POST')).toBe(false);
  });

  it('从留痕工具或工作台刷新离开前保护原备注', async () => {
    fixture(true);
    const user = userEvent.setup();
    openRoute('/fde/checklists');
    await user.click(await screen.findByRole('button', { name: originalTitle }));
    const drawer = within(await screen.findByRole('dialog', { name: '核对项留痕' }));
    const draft = drawer.getByLabelText('添加过程备注');
    fireEvent.change(draft, { target: { value: '尚未保存的内容' } });
    await user.click(drawer.getByRole('link', { name: '组织与权限' }));
    const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    await user.click(screen.getByRole('button', { name: '继续编辑' }));
    await waitFor(() => {
      if (title.isConnected) {
        const dialog = title.closest('[role="dialog"]')!;
        expect(dialog).toHaveClass('ant-zoom-leave-active');
        fireEvent(dialog, new Event('webkitAnimationEnd', { bubbles: true }));
      }
      expect(title).not.toBeInTheDocument();
    });
    expect(draft).toHaveValue('尚未保存的内容');
    await user.click(screen.getByRole('button', { name: '页签操作' }));
    await user.click(await screen.findByRole('menuitem', { name: '刷新当前页' }));
    expect(await screen.findByRole('button', { name: '继续编辑' })).toBeVisible();
    await user.click(screen.getByRole('button', { name: '舍弃' }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '核对项留痕' })).not.toBeInTheDocument());
    expect(screen.getByLabelText('当前地址')).toHaveTextContent('/fde/checklists');
  });

  it('提交中的留痕阻止链接、页签刷新和历史返回，保存后可正常离开', async () => {
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const requests = fixture(true, { beforeNoteSave: () => pending });
    const router = openRoute('/fde/checklists', '/system/organization');
    fireEvent.click(await screen.findByRole('button', { name: originalTitle }));
    const drawer = within(await screen.findByRole('dialog', { name: '核对项留痕' }));
    const note = drawer.getByLabelText('添加过程备注');
    fireEvent.change(note, { target: { value: '等待真实保存回执' } });
    fireEvent.click(drawer.getByRole('button', { name: '添加备注' }));
    await waitFor(() => expect(requests.mock.calls.some(([url, init]) =>
      String(url).endsWith('/items/11/notes') && init?.method === 'POST')).toBe(true));
    fireEvent.click(drawer.getByRole('link', { name: '组织与权限' }));
    fireEvent.click(screen.getByRole('button', { name: '页签操作' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '刷新当前页' }));
    await act(async () => { await router.navigate(-1); });
    expect(screen.getByLabelText('当前地址')).toHaveTextContent('/fde/checklists');
    expect(note).toBeVisible();
    expect(note).toHaveValue('等待真实保存回执');
    expect(screen.queryByRole('button', { name: '舍弃' })).not.toBeInTheDocument();
    await act(async () => { finish(); });
    expect(await drawer.findByText('等待真实保存回执', { exact: true })).toBeVisible();
    fireEvent.click(drawer.getByRole('link', { name: '组织与权限' }));
    expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
  });

  async function openPendingSearch() {
    const user = userEvent.setup();
    fireEvent.click(await screen.findByRole('button', { name: originalTitle }));
    const draft = await screen.findByLabelText('添加过程备注');
    fireEvent.change(draft, { target: { value: '离开作用域即清空' } });
    await user.click(draft);
    fireEvent.keyDown(draft, { key: 'k', ctrlKey: true });
    const search = await screen.findByRole('combobox', { name: quickSearchInput });
    const searchDialog = search.closest<HTMLElement>('[role="dialog"]')!;
    fireEvent.change(search, { target: { value: '系统设置' } });
    fireEvent.click(await screen.findByRole('option', { name: /^系统设置\s*页面$/ }));
    const staleDiscard = await screen.findByRole('button', { name: '舍弃' });
    return { draft, searchDialog, staleDiscard };
  }

  it('退出时清除未保存的留痕和待确认的快搜目标，不阻止安全卸载', async () => {
    const fdeFetch = fixture(true);
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/v1/auth/logout' && init?.method === 'POST') {
        const headers = new Headers(init.headers);
        expect(headers.get('Authorization')).toBe('Bearer fixture-session');
        expect(headers.get('X-Workspace-Id')).toBe('27');
        return new Response(null, { status: 204 });
      }
      return fdeFetch(input, init);
    });
    vi.stubGlobal('fetch', fetch);
    const router = openRoute('/fde/checklists');
    const { draft, searchDialog, staleDiscard } = await openPendingSearch();
    const staleDialog = staleDiscard.closest<HTMLElement>('[role="dialog"]')!;
    fireEvent.click(screen.getByRole('button', { name: '个人中心' }));
    const logout = await screen.findByRole('menuitem', { name: '退出登录' });
    await act(async () => { fireEvent.click(logout); });
    expect(await screen.findByRole('heading', { name: '登录工作台' })).toBeVisible();
    fireEvent.click(staleDiscard);
    await finishDialogClose(staleDialog);
    await finishDialogClose(searchDialog);
    expect(draft).not.toHaveFocus();
    expect(router.state.location.pathname).toBe('/');
    expect(screen.getByLabelText('当前地址')).toHaveTextContent(/^\/$/);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue('离开作用域即清空')).not.toBeInTheDocument();
    expect(sessionStorage.getItem('makb.session')).toBeNull();
    expect(fetch.mock.calls.filter(([input]) => String(input) === '/api/v1/auth/logout')).toHaveLength(1);
  });

  it('切换工作空间时取消旧快搜确认，迟到的舍弃不能访问旧目标', async () => {
    const next = { id: 28, code: 'factory-b', name: '二号工厂' };
    const requests = fixture(true, { secondWorkspace: next });
    const router = openRoute('/fde/checklists');
    const { draft, searchDialog, staleDiscard } = await openPendingSearch();
    const staleDialog = staleDiscard.closest<HTMLElement>('[role="dialog"]')!;
    const picker = screen.getByRole('combobox', { name: '企业工作空间' });
    fireEvent.mouseDown(picker);
    fireEvent.click(await screen.findByRole('option', { name: next.name }));
    expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
    fireEvent.click(staleDiscard);
    await finishDialogClose(staleDialog);
    await finishDialogClose(searchDialog);
    expect(draft).not.toHaveFocus();
    expect(router.state.location).toMatchObject({ pathname: '/system/organization', search: '' });
    expect(screen.queryByDisplayValue('离开作用域即清空')).not.toBeInTheDocument();
    const sections = screen.getByRole('navigation', { name: '组织与权限栏目' });
    fireEvent.click(within(sections).getByRole('button', { name: '部门' }));
    await waitFor(() => expect(requests.mock.calls.some(([url, init]) => String(url) === '/api/v1/system/depts'
      && new Headers(init?.headers).get('X-Workspace-Id') === String(next.id))).toBe(true));
    expect(requests.mock.calls.some(([url]) => String(url).includes('/system/settings'))).toBe(false);
  });
  it('筛选阶段、完成核对并支持新增、编辑、跳过及删除', async () => {
    fixture(true);
    const user = userEvent.setup();
    openRoute('/fde/checklists');
    const progress = await screen.findByRole('progressbar', { name: '总体进度' });
    expect(progress).toHaveAttribute('value', '0');
    await user.click(screen.getByRole('button', { name: /借势定靶/ }));
    const checklist = screen.getByRole('region', { name: '核对项清单' });
    expect(within(checklist).queryByRole('region', { name: '降本取数' })).not.toBeInTheDocument();

    await user.click(within(checklist).getByRole('checkbox', { name: `标记完成 ${originalTitle}` }));
    await waitFor(() => expect(progress).toHaveAttribute('value', '100'));
    expect(within(checklist).getByText('已完成 · 实施工程师')).toBeVisible();
    expect(checklist.querySelector('time')).toHaveAttribute('datetime', timestamp);

    await user.click(within(checklist).getByRole('button', { name: '新增核对项' }));
    const create = screen.getByRole('dialog', { name: '新增核对项' });
    await user.type(within(create).getByLabelText('核对项标题'), '核实尾批签收');
    await user.selectOptions(within(create).getByLabelText('快捷工具'), '/system/organization');
    await user.click(within(create).getByRole('button', { name: '保存核对项' }));
    const row = (await within(checklist).findByRole('button', { name: '核实尾批签收' })).closest('li')!;
    await user.click(within(row).getByRole('button', { name: '编辑' }));
    const edit = (await screen.findByText('编辑核对项')).closest<HTMLElement>('[role="dialog"]')!;
    await user.type(within(edit).getByLabelText('核对项标题'), '明细');
    await user.click(within(edit).getByRole('button', { name: '保存核对项' }));
    await within(row).findByRole('button', { name: '核实尾批签收明细' });
    await user.click(within(row).getByRole('button', { name: '本厂跳过' }));
    expect(await within(row).findByRole('button', { name: '恢复待办' })).toBeVisible();
    expect(progress).toHaveAttribute('value', '100');
    expect(screen.getByText('已完成 1 / 1 项 · 已跳过 1 项')).toBeVisible();
    await user.click(within(row).getByRole('button', { name: '删除' }));
    await user.click(within(screen.getByRole('dialog', { name: '删除核对项' })).getByRole('button', { name: '确认删除' }));
    await waitFor(() => expect(row).not.toBeInTheDocument());

    await user.click(within(checklist).getByRole('link', { name: '组织与权限' }));
    expect(screen.getByLabelText('当前地址')).toHaveTextContent('/system/organization');
  });

  it('在隔离抽屉写、改、删过程备注并上传和删除附件', async () => {
    fixture(true);
    const user = userEvent.setup();
    openRoute('/fde/checklists');
    const trigger = await screen.findByRole('button', { name: originalTitle });
    await user.click(trigger);
    const region = screen.getByRole('dialog', { name: '核对项留痕' });
    const drawer = within(region);
    const controlled = document.getElementById(trigger.getAttribute('aria-controls')!);
    expect(controlled).not.toBeNull();
    expect(region).toContainElement(controlled);
    await waitFor(() => expect(drawer.getByRole('heading', { name: originalTitle })).toHaveFocus());
    expect(drawer.getByText('内部过程档案 · 默认绝不进入企业员工问答与 MCP 检索')).toBeVisible();
    await user.type(drawer.getByLabelText('添加过程备注'), '经办人已核对');
    await user.click(drawer.getByRole('button', { name: '关闭留痕' }));
    const discardTitle = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    const confirmation = discardTitle.closest<HTMLElement>('[role="dialog"]')!;
    const discard = within(confirmation);
    await user.click(discard.getByRole('button', { name: '继续编辑' }));
    expect(drawer.getByLabelText('添加过程备注')).toHaveValue('经办人已核对');
    await waitFor(() => {
      if (discardTitle.isConnected) {
        expect(confirmation).toHaveClass('ant-zoom-leave-active');
        // jsdom 使用 rc-motion 的 WebKit 事件名，且不会自行完成 CSS 动画。
        fireEvent(confirmation, new Event('webkitAnimationEnd', { bubbles: true }));
      }
      expect(discardTitle).not.toBeInTheDocument();
    });
    await user.click(drawer.getByRole('button', { name: '添加备注' }));
    expect(await drawer.findByText('经办人已核对')).toBeVisible();
    expect(await screen.findByText('备注 1')).toBeVisible();

    await user.click(drawer.getByRole('button', { name: '编辑备注' }));
    const edit = (await screen.findByText('编辑过程备注')).closest<HTMLElement>('[role="dialog"]')!;
    await user.type(within(edit).getByLabelText('备注内容'), '签收日期');
    await user.click(within(edit).getByRole('button', { name: '保存备注' }));
    expect(await drawer.findByText('经办人已核对签收日期')).toBeVisible();
    await user.click(drawer.getByRole('button', { name: '删除备注' }));
    await user.click(within(screen.getByRole('dialog', { name: '删除过程备注' })).getByRole('button', { name: '确认删除' }));
    await drawer.findByText('还没有过程备注。');

    await user.upload(drawer.getByLabelText('上传附件'), new File(['访谈留痕'], fileName, { type: 'text/plain' }));
    expect(await drawer.findByText(fileName)).toBeVisible();
    expect(await screen.findByText('附件 1')).toBeVisible();
    await user.click(drawer.getByRole('button', { name: '删除附件' }));
    await user.click(within(screen.getByRole('dialog', { name: '删除过程附件' })).getByRole('button', { name: '确认删除' }));
    await drawer.findByText('还没有过程附件。');
    expect(await screen.findByText('附件 0')).toBeVisible();
    await user.click(drawer.getByRole('button', { name: '关闭留痕' }));
    expect(trigger).toHaveFocus();
  });

  it('保存完成状态失败时，新打开的编辑弹窗没有旧报错', async () => {
    fixture(true, { rejectCompletion: true });
    const user = userEvent.setup();
    openRoute('/fde/checklists');
    await user.click(await screen.findByRole('checkbox', { name: `标记完成 ${originalTitle}` }));
    expect(await screen.findByRole('alert')).toHaveTextContent('完成状态保存失败');
    await user.click(screen.getByRole('button', { name: '编辑' }));
    const dialog = screen.getByRole('dialog', { name: '编辑核对项' });
    expect(within(dialog).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('超过单份上限的附件在客户端提示并停止上传', async () => {
    const fetch = fixture(true);
    const user = userEvent.setup();
    openRoute('/fde/checklists');
    await user.click(await screen.findByRole('button', { name: originalTitle }));
    const drawer = within(screen.getByRole('dialog', { name: '核对项留痕' }));
    const oversized = new File(['内容'], fileName, { type: 'text/plain' });
    Object.defineProperty(oversized, 'size', { value: 26 * 1024 * 1024 });
    await user.upload(drawer.getByLabelText('上传附件'), oversized);
    expect(await drawer.findByRole('alert')).toHaveTextContent('附件不能超过 25 MiB');
    expect(fetch.mock.calls.some(([url, init]) => String(url).endsWith('/attachments') && init?.method === 'POST')).toBe(false);
  });

  it('按当前工作空间查看档案并使用鉴权请求下载', async () => {
    const fetch = fixture(true, { populated: true });
    const createObjectURL = vi.fn(() => 'blob:process-archive');
    const revokeObjectURL = vi.fn();
    class TestURL extends URL {
      static createObjectURL = createObjectURL;
      static revokeObjectURL = revokeObjectURL;
    }
    vi.stubGlobal('URL', TestURL);
    let downloadName: string | undefined;
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloadName = this.download;
    });
    try {
      openRoute('/fde/archive');
      expect(await screen.findByText('财务已确认签收口径。')).toBeVisible();
      await userEvent.click(screen.getByRole('button', { name: `下载 ${fileName}` }));
      await waitFor(() => expect(downloadName).toBe(fileName));
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      expect(fetch.mock.calls.some(([url]) => url === '/api/v1/fde/checklists/attachments/42/download')).toBe(true);
    } finally {
      click.mockRestore();
    }
  });

  it.each(['/fde/checklists', '/fde/archive'])('企业角色访问 %s 显示 403 且不请求 FDE 数据', async (path) => {
    const fetch = fixture(false);
    openRoute(path);
    expect(await screen.findByText('403', { exact: true })).toBeVisible();
    expect(screen.getByLabelText('当前地址')).toHaveTextContent(path);
    const nav = within(screen.getByRole('navigation', { name: '工作台导航' }));
    expect(nav.queryByText('FDE 入企治理')).not.toBeInTheDocument();
    expect(nav.queryByRole('link', { name: '内部过程档案' })).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([url]) => String(url).startsWith('/api/v1/fde/'))).toBe(false);
  });
});
