import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';
import { KnowledgeChat } from '../src/features/knowledge/chat/KnowledgeChat';
import type { LibraryTransfer } from '../src/features/knowledge/library/api';
import { ApiError, type Api } from '../src/lib/api';

const assets = '/exploration/assets';
const at = '2027-01-01T13:27:47.093446+00:00';
const documentMonitor = {
  id: 301, guide_id: null, kind: 'monitor', status: 'active', version: 1,
  title: '回水交接规程原问', created_at: at, updated_at: at, last_run_at: at, last_run_status: 'ok',
};
const businessMonitor = { ...documentMonitor, id: 302, title: '经营回款监控' };
const formerPayload = {
  question: '原问题标记：泵站交接核对',
  filename: '回水规程试验原件.md',
  detail: '合成交接原文明细',
  snapshot: '合成旧运行快照',
};
const formerMetric = { code: 'pressure', label: '旧运行压力指标', value: '929.31', unit: 'kPa' };
const normalMetric = { code: 'amount', label: '应收余额', value: '1827.25', unit: '元' };
const totalOne = /(?:(?:共|总计)\s*1\s*(?:次|条)|(?:总次数|运行次数|次数)\s*[:：]?\s*1(?:\D|$))/;

function pageOf<T>(items: T[]) {
  return { items, total: items.length, limit: 10, offset: 0 };
}

function openSaved(api: Api, preview: LibraryTransfer['preview'] = vi.fn()) {
  const view = render(<MemoryRouter><WorkbenchTheme><KnowledgeChat api={api}
    transfer={{ preview, upload: vi.fn(), download: vi.fn() } satisfies LibraryTransfer}
    stream={vi.fn()} hasWorkspace canRead={false} canExplore canSaveExploration workspaceId={42}
  /></WorkbenchTheme></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: '已保存路径' }));
  return view;
}

async function rowFor(title: string) {
  const row = (await screen.findByText((text) => text.startsWith(title + ' ·'))).closest('li');
  if (!row) throw new Error('保存路径未呈现为列表项');
  return within(row);
}

function returnFocus() {
  // 覆盖浏览器恢复可见与恢复窗口焦点的真实事件。
  const visibility = vi.spyOn(document, 'visibilityState', 'get');
  try {
    visibility.mockReturnValue('hidden');
    fireEvent(document, new Event('visibilitychange'));
    visibility.mockReturnValue('visible');
    fireEvent(document, new Event('visibilitychange'));
    fireEvent(window, new Event('focus'));
  } finally {
    visibility.mockRestore();
  }
}

async function openNormalResult(title: string) {
  const row = await rowFor(title);
  fireEvent.click(row.getByRole('button', { name: '运行结果' }));
  return within(await screen.findByRole('dialog', { name: '监控运行结果' }));
}

function noOldContent() {
  for (const text of [documentMonitor.title, formerMetric.label, formerMetric.value, ...Object.values(formerPayload)]) {
    expect(document.body).not.toHaveTextContent(text);
  }
}

function expectRunTime(container: HTMLElement) {
  const times = Array.from(container.querySelectorAll('time')).filter((time) => time.textContent?.trim());
  expect(times.map((time) => new Date(time.dateTime).getTime())).toEqual([new Date(at).getTime()]);
  expect(times[0]).toBeVisible();
}

describe('已保存路径的监控运行历史', () => {
  it.each([
    { metrics: [], shown: '当前没有可查看的监控指标。' },
    { metrics: [normalMetric], shown: '1827.25 元' },
  ])('恢复焦点只显示本次授权返回的指标（$shown）', async ({ metrics, shown }) => {
    const answer = '合成旧重跑答复';
    const rerun = {
      status: 'ok', answer, metrics: [formerMetric], plan: [], limitations: [], follow_up: null, draft: null,
      evidence: [{ source: 'document', document_id: 73, page_no: 1, filename: formerPayload.filename,
        excerpt: formerPayload.detail }],
    };
    const api = vi.fn(async (path: string) => {
      const url = new URL(path, 'https://example.test');
      if (url.pathname === assets) return pageOf([documentMonitor]);
      if (url.pathname === assets + '/301/run') return rerun;
      if (url.pathname === assets + '/301/observations') return pageOf([{ id: 19, at, status: 'ok', metrics }]);
      throw new Error('意外请求 ' + path);
    });
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL() { return 'blob:monitor-citation'; }
      static revokeObjectURL() {}
    });
    const preview = vi.fn<LibraryTransfer['preview']>().mockResolvedValue({ blob: new Blob(), pages: 1, bounds: undefined });
    openSaved(api as Api, preview);
    const monitor = await rowFor(documentMonitor.title);
    fireEvent.click(monitor.getByRole('button', { name: '重新查证' }));
    expect(await screen.findByText(answer)).toBeVisible();
    expect(screen.getByText('929.31 kPa')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: /回水规程试验原件/ }));
    const drawer = within(await screen.findByRole('dialog', { name: '引用原文' }));
    expect(await drawer.findByText(formerPayload.detail)).toBeVisible();

    returnFocus();

    expect(await screen.findByText(shown)).toBeVisible();
    expect(screen.queryByText(answer)).not.toBeInTheDocument();
    expect(screen.queryByText('929.31 kPa')).not.toBeInTheDocument();
    expect(screen.queryByText(formerPayload.detail)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /回水规程试验原件/ })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '引用原文' })).not.toBeInTheDocument());
    expect(api.mock.calls.filter(([path]) => path === assets + '/301/run')).toHaveLength(1);
  });

  it('MH01 资料改记合同后刷新，只能回看同一次运行的时间、状态和次数', async () => {
    let contract = false;
    const api = vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
      const url = new URL(path, 'https://example.test');
      if (options?.method && options.method !== 'GET') throw new Error('只读场景收到写入请求');
      if (url.pathname === assets) return pageOf([contract
        ? { ...documentMonitor, title: '历史监控', status: 'deferred', last_run_at: null, last_run_status: null }
        : documentMonitor]);
      if (url.pathname === assets + '/301/observations') return contract
        ? pageOf([{ at, status: 'ok' }])
        : pageOf([{ id: 19, at, status: 'ok', metrics: [formerMetric], ...formerPayload }]);
      throw new Error('意外请求 ' + path);
    });
    openSaved(api as Api);
    const original = await openNormalResult(documentMonitor.title);
    expect(await original.findByText(formerMetric.label)).toBeVisible();
    expect(await original.findByText(/查证完成/)).toBeVisible();
    expectRunTime(original.getByRole('list'));

    contract = true;
    returnFocus();

    const row = await rowFor('历史监控');
    await waitFor(noOldContent);
    expect(row.getAllByRole('button').map((button) => button.textContent?.trim())).toEqual(['运行历史']);
    expect(row.queryByRole('link')).not.toBeInTheDocument();
    const opened = screen.queryByRole('dialog', { name: /运行(?:历史|结果)/ });
    if (opened) fireEvent.click(within(opened).getByRole('button', { name: /Close|关闭/ }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: /运行(?:历史|结果)/ })).not.toBeInTheDocument());

    fireEvent.click(row.getByRole('button', { name: '运行历史' }));
    const history = within(await screen.findByRole('dialog', { name: /运行历史/ }));
    expect(await history.findByText(/查证完成/)).toBeVisible();
    expect(await history.findByText(totalOne)).toBeVisible();
    expectRunTime(history.getByRole('list'));
    expect(history.getAllByRole('listitem')).toHaveLength(1);
    expect(history.queryByRole('button', { name: /编辑|重新查证|授权|详情/ })).not.toBeInTheDocument();
    expect(history.queryByRole('link')).not.toBeInTheDocument();
    noOldContent();
    expect(api.mock.calls.some(([, options]) => options?.method && options.method !== 'GET')).toBe(false);
  });

  it('MH02 正常经营监控仍能看到指标和版本变更详情', async () => {
    const change = { id: 42, version: 1, actor_id: 16, at, status: 'active' };
    const api: Api = async <T,>(path: string) => {
      const url = new URL(path, 'https://example.test');
      switch (url.pathname) {
        case assets: return pageOf([businessMonitor]) as T;
        case assets + '/302/observations':
          return pageOf([{ id: 20, at, status: 'ok', metrics: [normalMetric] }]) as T;
        case assets + '/302/history': return pageOf([change]) as T;
        case assets + '/302/history/42': return { ...change, before: null, after: businessMonitor } as T;
        default: throw new Error('意外请求 ' + path);
      }
    };
    openSaved(api);
    const row = await rowFor(businessMonitor.title);
    expect(row.getByRole('button', { name: '重新查证' })).toBeEnabled();
    expect(row.getByRole('button', { name: '编辑' })).toBeEnabled();
    const result = await openNormalResult(businessMonitor.title);
    expect(await result.findByText(normalMetric.label)).toBeVisible();
    expect(result.getByText('1827.25 元')).toBeVisible();
    const dialog = screen.getByRole('dialog', { name: '监控运行结果' });
    fireEvent.click(result.getByRole('button', { name: /Close|关闭/ }));
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    fireEvent.click(row.getByRole('button', { name: /^(?:版本)?历史$/ }));
    const history = within(await screen.findByRole('dialog', { name: /查证资产历史|版本历史/ }));
    fireEvent.click(await within(await history.findByRole('list')).findByRole('button', { name: /启用/ }));
    expect(await history.findByText('变更后')).toBeVisible();
    expect(history.getByText('经营回款监控 · 启用')).toBeVisible();
  });

  it('MH03 焦点复核失权会清掉旧记录，另一位使用者也看不到该监控', async () => {
    let mayRead = true;
    const api: Api = async <T,>(path: string) => {
      const url = new URL(path, 'https://example.test');
      if (url.pathname === assets) return pageOf(mayRead ? [documentMonitor] : []) as T;
      if (url.pathname === assets + '/301/observations') {
        if (!mayRead) throw new ApiError(403, '当前权限无法查看运行记录。');
        return pageOf([{ id: 19, at, status: 'ok', metrics: [formerMetric] }]) as T;
      }
      throw new Error('意外请求 ' + path);
    };
    const owner = openSaved(api);
    const result = await openNormalResult(documentMonitor.title);
    expect(await result.findByText(formerMetric.label)).toBeVisible();

    mayRead = false;
    returnFocus();
    await waitFor(() => {
      noOldContent();
      expect(screen.queryByText(/查证完成/)).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /运行历史|运行结果/ })).not.toBeInTheDocument();
    });

    owner.unmount();
    const other: Api = async <T,>(path: string) => {
      if (new URL(path, 'https://example.test').pathname === assets) return pageOf([]) as T;
      throw new ApiError(404, '无可查看的监控。');
    };
    openSaved(other);
    expect(await screen.findByText(/没有保存的查证路径/)).toBeVisible();
    expect(screen.queryByRole('button', { name: /运行历史|运行结果/ })).not.toBeInTheDocument();
    noOldContent();
  });
});
