import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { Link, MemoryRouter, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../../lib/api';
import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import { createLibraryTransfer } from '../../knowledge/library/api';
import type { DocumentEvidence, Snapshot } from '../playbook/api';
import { createReportDownload } from './api';
import { ReportsPage } from './ReportsPage';

function ReportHarness({ token, path, children, download = vi.fn() }: {
  token: string; path: string; children?: ReactNode; download?: ReturnType<typeof createReportDownload>;
}) {
  return <WorkbenchTheme><MemoryRouter initialEntries={[path]}>
    <ReportsPage api={createApi(token, 4)} transfer={createLibraryTransfer(token, 4, vi.fn())}
      download={download} available canRead />
    {children}
  </MemoryRouter></WorkbenchTheme>;
}

function CurrentAddress() {
  const address = useLocation();
  return <output aria-label="当前地址">{address.pathname}{address.search}</output>;
}

const previousReport = {
  id: 57, title: '已分享履约周报', scene: 'fulfillment', generated_at: '2026-12-25T01:00:00Z',
  saved_at: '2026-12-25T01:01:00Z', can_share: false,
};

function reportList(items: object[]) {
  return Response.json(items, { headers: { 'X-Total-Count': String(items.length) } });
}

const reportMarker = 'a'.repeat(64);
const alternateMarker = 'b'.repeat(64);

function protectedDetail<T>(report: T, marker: string | null = reportMarker) {
  return Response.json(report, { headers: marker === null ? {} : { 'X-Report-Projection': marker } });
}

test.each([
  { name: '文件的标记不同', initial: reportMarker, file: alternateMarker, fresh: reportMarker },
  { name: '文件缺少标记', initial: reportMarker, file: null, fresh: reportMarker },
  { name: '文件标记畸形', initial: reportMarker, file: 'invalid', fresh: reportMarker },
  { name: '起点缺少标记', initial: null, file: reportMarker, fresh: reportMarker },
  { name: '新详情缺少标记', initial: reportMarker, file: reportMarker, fresh: null },
  { name: '新详情标记不同', initial: reportMarker, file: reportMarker, fresh: alternateMarker },
])('导出授权回执不完整时不交付 $name', async ({ initial, file, fresh }) => {
  const anchor = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  const objectUrl = vi.fn(() => 'blob:protected-report');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: objectUrl, revokeObjectURL: vi.fn() }));
  const details = { ...previousReport, snapshot: null };
  let reads = 0;
  const response = new Response('合成导出', { headers: file === null ? {} : { 'X-Report-Projection': file } });
  const blob = vi.spyOn(response, 'blob');
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path.endsWith('/57/export')) return response;
    if (path.endsWith('/reports/57')) return protectedDetail(details, ++reads === 1 ? initial : fresh);
    return reportList([previousReport]);
  }));
  try {
    render(<ReportHarness token="synthetic-projection" path="/analysis/reports?report_id=57"
      download={createReportDownload('synthetic-projection', 4, vi.fn())} />);
    await userEvent.click(await screen.findByRole('button', { name: '导出报告' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'PDF' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '导出报告' })).toBeEnabled());
    expect(anchor).not.toHaveBeenCalled();
    expect(objectUrl).not.toHaveBeenCalled();
    if (initial === file && initial !== null) {
      expect(blob).toHaveBeenCalledOnce();
      expect(reads).toBe(2);
    }
  } finally { anchor.mockRestore(); }
});

test.each([
  ['PDF', 'pdf'], ['Word', 'docx'], ['Excel', 'xlsx'], ['Markdown', 'md'], ['JSON', 'json'],
])('三份相同授权回执只交付一次 %s', async (name, format) => {
  const file = deferredReportResponse<Blob>();
  const response = new Response(null, { headers: { 'X-Report-Projection': reportMarker } });
  const readBlob = vi.spyOn(response, 'blob').mockReturnValue(file.pending);
  let ready = false;
  const detailReads: boolean[] = [];
  const anchor = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  vi.stubGlobal('URL', Object.assign(class extends URL {}, {
    createObjectURL: vi.fn(() => 'blob:synthetic-projection'), revokeObjectURL: vi.fn(),
  }));
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname.endsWith('/57/export')) {
      expect(url.searchParams.get('format')).toBe(format);
      return response;
    }
    if (url.pathname.endsWith('/reports/57')) {
      detailReads.push(ready);
      return protectedDetail({ ...previousReport, snapshot: null });
    }
    return reportList([previousReport]);
  }));
  try {
    render(<ReportHarness token="synthetic-formats" path="/analysis/reports?report_id=57"
      download={createReportDownload('synthetic-formats', 4, vi.fn())} />);
    await userEvent.click(await screen.findByRole('button', { name: '导出报告' }));
    fireEvent.click(await screen.findByRole('menuitem', { name }));
    await waitFor(() => expect(readBlob).toHaveBeenCalledOnce());
    expect(detailReads).toEqual([false]);
    expect(anchor).not.toHaveBeenCalled();
    ready = true;
    await act(async () => file.resolve(new Blob(['合成文件'])));
    await waitFor(() => expect(anchor).toHaveBeenCalledOnce());
    expect(detailReads).toEqual([false, true]);
  } finally { anchor.mockRestore(); }
});

test('拒绝前的旧列表不得解除屏蔽，重新分享后的新列表可恢复并再次撤回', async () => {
  const oldList = deferredReportResponse<Response>();
  let authorized = false;
  let listReads = 0;
  const fetchReport = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path.endsWith('/reports/57')) return authorized ? protectedDetail({ ...previousReport, snapshot: null })
      : Response.json({ detail: '该报告已撤回' }, { status: 403 });
    if (++listReads === 1) return oldList.pending;
    return reportList(authorized ? [previousReport] : []);
  });
  vi.stubGlobal('fetch', fetchReport);
  render(<ReportHarness token="synthetic-reshare" path="/analysis/reports?report_id=57">
    <Link to="/analysis/reports">回到报告列表</Link>
  </ReportHarness>);
  expect(await screen.findByText('该报告已撤回')).toBeVisible();
  await act(async () => oldList.resolve(reportList([previousReport])));
  fireEvent.click(screen.getByText('回到报告列表'));
  expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();
  authorized = true;
  await act(async () => fireEvent.focus(window));
  const restored = await screen.findByRole('button', { name: previousReport.title });
  fireEvent.click(restored);
  expect(await screen.findByRole('heading', { name: previousReport.title })).toBeVisible();
  authorized = false;
  await act(async () => fireEvent.focus(window));
  expect(await screen.findByText('该报告已撤回')).toBeVisible();
  expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();
  expect(listReads).toBe(3);
});

function deferredReportResponse<T>() {
  let resolve!: (value: T) => void;
  const pending = new Promise<T>((done) => { resolve = done; });
  return { resolve, pending };
}

function trackReportTimer() {
  const timers = new Map<number, () => void>();
  const browser: Window = window;
  const start = browser.setTimeout.bind(browser);
  const clear = browser.clearTimeout.bind(browser);
  let latest = 0;
  const register = vi.spyOn(browser, 'setTimeout').mockImplementation((handler, delay, ...args) => {
    if (delay !== 15_000 || typeof handler !== 'function') return start(handler, delay, ...args);
    const handle = --latest;
    timers.set(handle, () => handler(...args));
    return handle;
  });
  const cancel = vi.spyOn(browser, 'clearTimeout').mockImplementation((handle) => {
    if (handle !== undefined && handle < 0) timers.delete(handle);
    else clear(handle);
  });
  return {
    count: () => timers.size,
    expire() {
      expect(timers.size).toBe(1);
      const [[handle, run]] = timers;
      timers.delete(handle);
      run();
    },
    restore() { register.mockRestore(); cancel.mockRestore(); },
  };
}

test.each(['聚焦', '定时'])('接收方在途导出期间%s复核撤权并拦住迟到文件', async (trigger) => {
  const bytes = deferredReportResponse<Blob>();
  const file = new Response(null, { headers: { 'X-Report-Projection': reportMarker } });
  const blob = vi.spyOn(file, 'blob').mockReturnValue(bytes.pending);
  const anchor = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  const createObjectURL = vi.fn(() => 'blob:report-test');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL, revokeObjectURL: vi.fn() }));
  const timer = trackReportTimer();
  let revoked = false;
  let exportSignal: AbortSignal | null | undefined;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path === '/api/v1/analysis/reports') return reportList(revoked ? [] : [previousReport]);
    if (path.endsWith('/57/export')) { exportSignal = request?.signal; return file; }
    if (path.endsWith('/reports/57')) return revoked ? Response.json({ detail: '在途期间报告已撤回' }, { status: 403 })
      : protectedDetail({ ...previousReport, snapshot: null, data_notice: '在途导出可见片段' });
    throw new Error(path);
  }));
  try {
    render(<ReportHarness token="synthetic-recipient" path="/analysis/reports?report_id=57"
      download={createReportDownload('synthetic-recipient', 4, vi.fn())} />);
    await userEvent.setup().click(await screen.findByRole('button', { name: '导出报告' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'PDF' }));
    await waitFor(() => expect(blob).toHaveBeenCalledOnce());
    expect(timer.count()).toBe(1);
    revoked = true;
    await act(async () => { if (trigger === '聚焦') fireEvent.focus(window); else timer.expire(); });
    expect(await screen.findByText('在途期间报告已撤回')).toBeVisible();
    expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();
    expect(screen.queryByText('在途导出可见片段')).not.toBeInTheDocument();
    expect(exportSignal?.aborted).toBe(true);
    await act(async () => bytes.resolve(new Blob(['synthetic'])));
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(anchor).not.toHaveBeenCalled();
  } finally { timer.restore(); anchor.mockRestore(); }
});

test('从历史地址直接进入不读业务，回当前才开始鉴权', async () => {
  const fetch = vi.fn(async () => reportList([]));
  vi.stubGlobal('fetch', fetch);
  const base = '/analysis/reports?report_id=57';
  render(<ReportHarness token="synthetic-history-recipient" path={`${base}&history.panel=1`}>
    <Link to={base}>返回业务列表</Link>
  </ReportHarness>);
  await act(async () => {});
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('返回业务列表'));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
});

test('在途报告读取进入历史时取消，迟到旧响应在返回时不能复显', async () => {
  const stale = deferredReportResponse<Response>();
  const fresh = deferredReportResponse<Response>();
  const signals: (AbortSignal | null | undefined)[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path.endsWith('/reports/57')) {
      signals.push(request?.signal);
      return signals.length === 1 ? stale.pending : fresh.pending;
    }
    return reportList([]);
  }));
  const address = '/analysis/reports?report_id=57';
  render(<ReportHarness token="synthetic-recipient" path={address}>
    <Link to={`${address}&history.panel=1`}>切入历史</Link><Link to={address}>返回业务</Link>
  </ReportHarness>);
  await waitFor(() => expect(signals).toHaveLength(1));
  fireEvent.click(screen.getByText('切入历史'));
  await waitFor(() => expect(signals[0]?.aborted).toBe(true));
  await act(async () => stale.resolve(Response.json({ ...previousReport, snapshot: null, data_notice: '旧回执' })));
  fireEvent.click(screen.getByText('返回业务'));
  await waitFor(() => expect(signals).toHaveLength(2));
  expect(screen.queryByText('旧回执')).not.toBeInTheDocument();
  await act(async () => fresh.resolve(Response.json({ ...previousReport, snapshot: null, data_notice: '新授权回执' })));
  expect(await screen.findByText('新授权回执')).toBeVisible();
});

test('报告复核遮蔽原依据后，仅从新回执恢复同一依据的整页原件', async ({ annotate, onTestFinished }) => {
  const evidence: DocumentEvidence = { kind: 'document', document_id: 8, evidence_id: 9, filename: '合成原件.pdf',
    document_version: '1', contract_no: 'T-1', label: '合成依据', page_no: 1, bbox: [0, 0, 1, 1], text: '原依据正文' };
  const chart = { title: '合成图', unit: '件', categories: [], series: [] };
  const snapshot: Snapshot = { scene: 'fulfillment', business_date: '2026-12-25', generated_at: previousReport.generated_at,
    data_updated_at: null, mapping_version_id: null, ruling_version_id: null, ruling_method: null, batch_ids: [],
    source_systems: [], metrics: {}, metric_definitions: {}, rows: [], checks: [], chart, trend: chart,
    warnings: [], limitations: [], narrative: '合成快照', evidence_notice: null, evidence: [evidence] };
  let refresh: Promise<Response> | undefined;
  let reads = 0;
  const detailStatuses: number[] = [];
  const detailResponses = new Set<Response>();
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: vi.fn(() => 'blob:checked-page'), revokeObjectURL: vi.fn() }));
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const { pathname: path, search } = new URL(String(input), 'http://localhost');
    if (path === `/api/v1/analysis/reports/${previousReport.id}` && search === '' && request?.method === 'GET') {
      reads += 1;
      const response = refresh ? await refresh : Response.json({ ...previousReport, snapshot });
      detailStatuses.push(response.status);
      detailResponses.add(response);
      return response;
    }
    if (path.endsWith('/formal-evidence/9')) return Response.json({ eligible_for_formal: true });
    if (path.endsWith('/documents/8/preview')) return new Response('page', { headers: { 'Content-Type': 'image/png' } });
    if (path.endsWith('/analysis/reports')) return reportList([previousReport]);
    throw new Error(path);
  }));
  let firstContent: { evidenceReady: boolean; chartsPending: boolean; figures: number } | undefined;
  let firstEvidenceButton: HTMLElement | null = null;
  const observed = new MutationObserver(() => {
    const dialog = screen.queryByText(snapshot.narrative, { exact: true })?.closest<HTMLElement>('[role="dialog"]');
    if (!dialog) return;
    firstEvidenceButton = within(dialog).queryByRole('button', { name: evidence.filename });
    firstContent = {
      evidenceReady: firstEvidenceButton !== null,
      chartsPending: within(dialog).queryByText('正在加载图表…', { exact: true }) !== null,
      figures: dialog.querySelectorAll('figure').length,
    };
    observed.disconnect();
  });
  observed.observe(document.body, { childList: true, subtree: true, characterData: true });
  onTestFinished(() => observed.disconnect());
  const imageName = `${evidence.filename}，第 ${evidence.page_no} 页`;
  function captureOriginalImage() {
    const images = screen.queryAllByRole('img', { name: imageName });
    if (!images.length) return;
    try {
      expect(images).toHaveLength(1);
      const [image] = images;
      expect(image).toBeInTheDocument();
      expect(image).toBeVisible();
      return { image };
    } catch (error) {
      // waitFor 只等待首次命中，命中后的断言失败原样抛出。
      return { error };
    }
  }
  async function visibleOriginalImage() {
    const result = captureOriginalImage() ?? await waitFor(() => {
      const first = captureOriginalImage();
      if (!first) throw new Error('未观察到整页原件图像提交');
      return first;
    });
    if ('error' in result) throw result.error;
    return result.image;
  }
  function expectSameVisibleOriginal(image: HTMLElement) {
    expect(image).toBeInTheDocument();
    expect(screen.getByRole('img', { name: imageName })).toBe(image);
    expect(image).toBeVisible();
  }
  render(<ReportHarness token="synthetic-recipient" path="/analysis/reports?report_id=57" />);
  await waitFor(() => {
    expect(reads).toBe(1);
    expect(detailStatuses).toEqual([200]);
  });
  const detail = within(await screen.findByRole('dialog', { name: previousReport.title }));
  expect(detail.getByRole('heading', { name: previousReport.title })).toBeVisible();
  expect(await detail.findByText(snapshot.narrative, { exact: true })).toBeVisible();
  const original = detail.getByRole('button', { name: evidence.filename });
  expect(original).toBe(firstEvidenceButton);
  expect(original).toBeInTheDocument();
  expect(original).toBeVisible();
  expect(firstContent).toEqual({ evidenceReady: true, chartsPending: true, figures: 0 });
  expect(reads).toBe(1);
  await userEvent.setup().click(original);
  const openOriginal = await screen.findByRole('button', { name: '查看整页原件定位' });
  await act(async () => { fireEvent.click(openOriginal); });
  const initialImage = await visibleOriginalImage();
  expect(await detail.findAllByText('所选范围暂无可绘制的记录。', { exact: true })).toHaveLength(2);
  const next = deferredReportResponse<Response>();
  expectSameVisibleOriginal(initialImage);
  expect(reads).toBe(1);
  refresh = next.pending;
  fireEvent.focus(window);
  await waitFor(() => expect(reads).toBe(2));
  expect(screen.queryByText('原依据正文')).not.toBeInTheDocument();
  expect(screen.queryByRole('img', { name: '合成原件.pdf，第 1 页' })).not.toBeInTheDocument();
  expect(initialImage).not.toBeInTheDocument();
  await act(async () => next.resolve(Response.json({ ...previousReport, snapshot: {
    ...snapshot, evidence: [{ ...evidence, text: '新授权依据正文' }],
  } })));
  expect(await screen.findByText('新授权依据正文')).toBeVisible();
  const restoredImage = await visibleOriginalImage();
  expect(restoredImage).not.toBe(initialImage);
  expect(screen.queryByText('原依据正文')).not.toBeInTheDocument();

  const changed = deferredReportResponse<Response>();
  expectSameVisibleOriginal(restoredImage);
  expect(reads).toBe(2);
  refresh = changed.pending;
  fireEvent.focus(window);
  await waitFor(() => expect(reads).toBe(3));
  await act(async () => changed.resolve(Response.json({ ...previousReport, snapshot: {
    ...snapshot, evidence: [{ ...evidence, evidence_id: 10, filename: '后续原件.pdf', text: '变更后的其余依据' }],
  } })));
  expect(await screen.findByRole('button', { name: '后续原件.pdf' })).toBeVisible();
  expect(screen.queryByRole('dialog', { name: '原始依据' })).not.toBeInTheDocument();
  expect(screen.queryByRole('img', { name: '合成原件.pdf，第 1 页' })).not.toBeInTheDocument();
  expect(restoredImage).not.toBeInTheDocument();
  expect(reads).toBe(3);
  expect(detailStatuses).toEqual([200, 200, 200]);
  expect(detailResponses.size).toBe(3);
  await annotate(JSON.stringify({ firstContent: firstContent ?? null }), '报告正文首次提交');
});

test('报告快照有数据时保留分类图与趋势图', async () => {
  const chart = {
    title: '合成分类', unit: '件', categories: ['甲', '乙'], series: [{ name: '数量', data: ['3', '5'] }],
  };
  const trend = {
    title: '合成趋势', unit: '件', categories: ['一月', '二月'], series: [{ name: '数量', data: ['1', '2'] }],
  };
  const snapshot: Snapshot = {
    scene: 'fulfillment', business_date: '2026-12-25', generated_at: previousReport.generated_at,
    data_updated_at: null, mapping_version_id: null, ruling_version_id: null, ruling_method: null,
    batch_ids: [], source_systems: [], metrics: {}, metric_definitions: {}, rows: [], checks: [],
    chart, trend, warnings: [], limitations: [], narrative: '有数据的合成快照', evidence_notice: null, evidence: [],
  };
  const next = deferredReportResponse<Response>();
  let reads = 0;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const { pathname: path } = new URL(String(input), 'http://localhost');
    if (path === `/api/v1/analysis/reports/${previousReport.id}`) {
      return ++reads === 1 ? Response.json({ ...previousReport, snapshot }) : next.pending;
    }
    if (path.endsWith('/analysis/reports')) return reportList([previousReport]);
    throw new Error(path);
  }));
  render(<ReportHarness token="synthetic-recipient" path="/analysis/reports?report_id=57" />);
  expect(await screen.findByText(snapshot.narrative, { exact: true })).toBeVisible();
  const charts = await screen.findByRole('img', { name: `${chart.title}与${trend.title}` });
  expect(within(charts).getByText(chart.title, { exact: true })).toBeVisible();
  expect(within(charts).getByText(trend.title, { exact: true })).toBeVisible();
  expect(charts.querySelectorAll('figure svg')).toHaveLength(2);

  const originalSvgs = [...charts.querySelectorAll('figure svg')];
  expect(reads).toBe(1);
  fireEvent.focus(window);
  await waitFor(() => expect(reads).toBe(2));
  expect(charts).not.toBeInTheDocument();
  await act(async () => next.resolve(Response.json({ ...previousReport, snapshot: {
    ...snapshot, trend: { ...trend, categories: [], series: [] },
  } })));
  const empty = await screen.findByText('所选范围暂无可绘制的记录。', { exact: true });
  const mixed = screen.getByRole('img', { name: `${chart.title}与${trend.title}` });
  expect(mixed).toContainElement(empty);
  expect(reads).toBe(2);
  const populatedFigure = within(mixed).getByText(chart.title, { exact: true }).closest('figure');
  const emptyFigure = within(mixed).getByText(trend.title, { exact: true }).closest('figure');
  expect(populatedFigure?.querySelectorAll('svg')).toHaveLength(1);
  expect(emptyFigure?.querySelector('svg')).toBeNull();
  expect(within(mixed).getByText('所选范围暂无可绘制的记录。', { exact: true })).toBeVisible();
  for (const svg of originalSvgs) expect(svg).not.toBeInTheDocument();
});

test('持续可见的接收方自动复核，撤回后清除列表与已打开报告', async () => {
  let revoked = false;
  const pending = deferredReportResponse<Response>();
  const timer = trackReportTimer();
  try {
    const fetch = vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), 'http://localhost').pathname;
      if (path === '/api/v1/analysis/reports') {
        return Response.json(revoked ? [] : [previousReport], { headers: { 'X-Total-Count': revoked ? '0' : '1' } });
      }
      if (path === '/api/v1/analysis/reports/57') return revoked
        ? pending.pending
        : Response.json({ ...previousReport, snapshot: null, data_notice: '可读范围内的合成内容' });
      throw new Error(`未预期的请求 ${path}`);
    });
    vi.stubGlobal('fetch', fetch);
    render(<ReportHarness token="synthetic-recipient" path="/analysis/reports?report_id=57" />);
    expect(await screen.findByText('可读范围内的合成内容')).toBeVisible();
    expect(await screen.findByRole('button', { name: previousReport.title })).toBeVisible();
    await act(async () => {});
    revoked = true;
    const detailReads = () => fetch.mock.calls.filter(([url]) => String(url).endsWith('/reports/57'));
    await act(async () => timer.expire());
    await waitFor(() => expect(detailReads()).toHaveLength(2));
    await act(async () => fireEvent.focus(window));
    expect(detailReads()).toHaveLength(2);
    await act(async () => pending.resolve(Response.json({ detail: '报告已撤回' }, { status: 403 })));
    expect(await screen.findByText('报告已撤回')).toBeVisible();
    expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();
    expect(screen.queryByText('可读范围内的合成内容')).not.toBeInTheDocument();
    expect(detailReads()).toHaveLength(2);
  } finally {
    timer.restore();
  }
});

test('同一报告聚焦复核成功后恢复已选分享对象和风险确认草稿', async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { complete = resolve; });
  let recheck = false;
  const report = { ...previousReport, can_share: true, snapshot: null, data_notice: '可授权的合成报告' };
  const fetch = vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path === '/api/v1/analysis/reports') return Response.json([], { headers: { 'X-Total-Count': '0' } });
    if (path === '/api/v1/analysis/reports/57') return recheck ? pending : Response.json(report);
    if (path.endsWith('/share-options')) return Response.json({ users: [{ id: 6, name: '合成经办' }], departments: [] });
    if (path.endsWith('/share') && request?.method === 'POST') return Response.json({ detail: '接收方权限范围较窄' }, { status: 409 });
    throw new Error(`未预期的请求 ${path}`);
  });
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<ReportHarness token="synthetic-owner" path="/analysis/reports?report_id=57" />);
  await user.click(await screen.findByRole('button', { name: '分享' }));
  await user.click(await screen.findByRole('checkbox', { name: '合成经办' }));
  await user.click(within(screen.getByRole('dialog', { name: '指定分享对象' })).getByRole('button', { name: '分享' }));
  expect(await screen.findByText('接收方权限范围较窄')).toBeVisible();
  recheck = true;
  fireEvent(window, new Event('focus'));
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => String(url).endsWith('/reports/57'))).toHaveLength(2));
  expect(screen.queryByText('可授权的合成报告')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '确认分享' })).not.toBeInTheDocument();
  await act(async () => complete(Response.json(report)));
  const risk = within(await screen.findByRole('dialog', { name: '确认分享风险' }));
  expect(risk.getByText('接收方权限范围较窄')).toBeVisible();
  await user.click(risk.getByRole('button', { name: '返回修改' }));
  expect(await screen.findByRole('checkbox', { name: '合成经办' })).toBeChecked();
});

test('历史页签打开时停止报告复核，返回业务页先重新授权', async () => {
  let finish!: (response: Response) => void;
  const next = new Promise<Response>((resolve) => { finish = resolve; });
  const timer = trackReportTimer();
  try {
    let returning = false;
    const fetch = vi.fn(async (input: RequestInfo | URL) => {
      const request = new URL(String(input), 'http://localhost');
      if (request.pathname === '/api/v1/analysis/reports') return Response.json([], { headers: { 'X-Total-Count': '0' } });
      if (request.pathname.endsWith('/reports/57')) {
        return returning ? next : Response.json({ ...previousReport, snapshot: null, data_notice: '同一报告合成段落' });
      }
      throw new Error(`未预期的请求 ${request.pathname}`);
    });
    vi.stubGlobal('fetch', fetch);
    const address = '/analysis/reports?report_id=57';
    render(<ReportHarness token="synthetic-history-recipient" path={address}>
      <Link to={`${address}&history.panel=1`}>打开历史页签</Link>
      <Link to={address}>返回当前报告</Link>
    </ReportHarness>);
    expect(await screen.findByText('同一报告合成段落')).toBeVisible();
    await waitFor(() => expect(timer.count()).toBe(1));
    await act(async () => fireEvent.click(screen.getByText('打开历史页签')));
    expect(screen.queryByText('同一报告合成段落')).not.toBeInTheDocument();
    expect(timer.count()).toBe(0);
    await act(async () => fireEvent.focus(window));
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith('/reports/57'))).toHaveLength(1);
    returning = true;
    fireEvent.click(screen.getByText('返回当前报告'));
    await waitFor(() => expect(fetch.mock.calls.filter(([url]) => String(url).endsWith('/reports/57'))).toHaveLength(2));
    expect(screen.queryByText('同一报告合成段落')).not.toBeInTheDocument();
    await act(async () => finish(Response.json({ detail: '报告已不可访问' }, { status: 404 })));
    expect(await screen.findByText('报告已不可访问')).toBeVisible();
  } finally {
    timer.restore();
  }
});

test('接收方已打开的报告在窗口重新聚焦时重核并隐藏撤回的内容', async () => {
  let revoked = false;
  let finish!: (response: Response) => void;
  const recheck = new Promise<Response>((resolve) => { finish = resolve; });
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path === '/api/v1/analysis/reports') {
      return Response.json(revoked ? [] : [previousReport], { headers: { 'X-Total-Count': revoked ? '0' : '1' } });
    }
    if (path === '/api/v1/analysis/reports/57') {
      return revoked ? recheck : Response.json({ ...previousReport, snapshot: null, data_notice: '接收方专属合成片段' });
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  vi.stubGlobal('fetch', fetch);
  render(<ReportHarness token="synthetic-recipient" path="/analysis/reports?report_id=57" />);
  expect(await screen.findByText('接收方专属合成片段')).toBeVisible();
  revoked = true;
  fireEvent(window, new Event('focus'));
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => String(url).endsWith('/reports/57'))).toHaveLength(2));
  expect(screen.queryByText('接收方专属合成片段')).not.toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: previousReport.title })).not.toBeInTheDocument();
  await act(async () => finish(Response.json({ detail: '该报告分享已撤回' }, { status: 403 })));
  expect(await screen.findByText('该报告分享已撤回')).toBeVisible();
  expect(screen.queryByRole('button', { name: '导出报告' })).not.toBeInTheDocument();
});

test('报告删除晚到时保留后续报告和筛选地址', async () => {
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  const nextReport = { ...previousReport, id: 61, title: '后续交付报告', can_share: true };
  const destination = '/analysis/reports?report_id=61&q=交付';
  const fetch = vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/analysis/reports') {
      return Response.json([nextReport], { headers: { 'X-Total-Count': '1' } });
    }
    if (url.pathname === '/api/v1/analysis/reports/57') {
      if (request?.method === 'DELETE' && url.searchParams.get('confirm') === 'true') return pending;
      return Response.json({ ...previousReport, can_share: true, snapshot: null });
    }
    if (url.pathname === '/api/v1/analysis/reports/61') return Response.json({ ...nextReport, snapshot: null });
    throw new Error(`未预期的请求 ${url.pathname}`);
  });
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<ReportHarness token="synthetic-report-owner" path="/analysis/reports?report_id=57">
    <Link to={destination}>打开后续报告</Link><CurrentAddress />
  </ReportHarness>);
  await user.click(await screen.findByRole('button', { name: '删除报告' }));
  await user.click(within(await screen.findByRole('dialog', { name: '删除报告' })).getByRole('button', { name: '确认删除' }));
  await waitFor(() => expect(fetch.mock.calls.some(([, request]) => request?.method === 'DELETE')).toBe(true));
  fireEvent.click(screen.getByText('打开后续报告'));
  expect(await screen.findByRole('heading', { name: nextReport.title })).toBeVisible();
  await act(async () => finish(new Response(null, { status: 204 })));
  expect(screen.getByLabelText('当前地址')).toHaveTextContent(destination);
  expect(screen.getByRole('heading', { name: nextReport.title })).toBeVisible();
});

test('按直达链接打开报告，查看分享对象并撤回', async () => {
  const report = {
    id: 58, title: '履约周报', scene: 'fulfillment', generated_at: '2026-12-25T01:00:00Z',
    saved_at: '2026-12-25T01:01:00Z', can_share: true,
  };
  let shared = true;
  const fetch = vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/analysis/reports') {
      return Response.json([], { headers: { 'X-Total-Count': '0' } });
    }
    if (url.pathname === '/api/v1/analysis/reports/58') return Response.json({ ...report, snapshot: null });
    if (url.pathname === '/api/v1/analysis/reports/58/shares') {
      if (request?.method === 'DELETE' && url.searchParams.get('confirm') === 'true') {
        shared = false;
        return new Response(null, { status: 204 });
      }
      return Response.json({ users: shared ? [{ id: 7, name: '陈经办' }] : [], departments: [] });
    }
    throw new Error(`未预期的请求 ${url.pathname}`);
  });
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<WorkbenchTheme><MemoryRouter initialEntries={['/analysis/reports?report_id=58']}>
    <ReportsPage api={createApi('reports-session', 4)} transfer={createLibraryTransfer('reports-session', 4, vi.fn())}
      download={vi.fn()} available canRead />
  </MemoryRouter></WorkbenchTheme>);
  await user.click(await screen.findByRole('button', { name: '已分享给谁' }));
  const shares = await screen.findByRole('dialog', { name: '已分享给谁' });
  expect(await within(shares).findByText('陈经办')).toBeVisible();
  await user.click(within(shares).getByRole('button', { name: '撤回分享' }));
  const confirm = await screen.findByRole('dialog', { name: '撤回分享' });
  await user.click(within(confirm).getByRole('button', { name: '确认撤回' }));
  expect(await screen.findByText('暂无分享对象')).toBeVisible();
  expect(screen.queryByText('陈经办')).not.toBeInTheDocument();
});

test('受限分享返回后可继续编辑或舍弃，重新确认仅给接收方显示授权投影', async () => {
  const report = { id: 59, title: '交付计划周报', scene: 'fulfillment', generated_at: '2026-12-25T01:00:00Z',
    saved_at: '2026-12-25T01:01:00Z', can_share: true };
  const posts: { user_ids: number[]; department_ids: number[]; acknowledge_restricted: boolean }[] = [];
  let shared = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    const receiver = new Headers(request?.headers).get('Authorization') === 'Bearer test-recipient';
    if (url.pathname === '/api/v1/analysis/reports') {
      const visible = !receiver || shared;
      return Response.json(visible ? [{ ...report, can_share: !receiver }] : [], { headers: { 'X-Total-Count': visible ? '1' : '0' } });
    }
    if (url.pathname === '/api/v1/analysis/reports/59') {
      if (receiver && !shared) return Response.json({ detail: '当前无法查阅此报告' }, { status: 403 });
      return Response.json({ ...report, can_share: !receiver, snapshot: null,
        data_notice: receiver ? '报告包含超出当前可查范围的经营数据，本次仅显示报告信息。' : '范围内原始数据：合成编码 HW-924。' });
    }
    if (url.pathname.endsWith('/share-options')) return Response.json({ users: [{ id: 6, name: '接收经办' }], departments: [] });
    if (url.pathname.endsWith('/share') && request?.method === 'POST') {
      const value = JSON.parse(String(request.body));
      posts.push(value);
      if (!value.acknowledge_restricted) return Response.json({ detail: '所选人员的经营数据范围小于报告范围。' }, { status: 409 });
      shared = true;
      return new Response(null, { status: 204 });
    }
    throw new Error(`未预期的请求 ${url.pathname}`);
  }));
  const user = userEvent.setup();
  function show(token: string, path: string) {
    return render(<WorkbenchTheme><MemoryRouter initialEntries={[path]}>
      <ReportsPage api={createApi(token, 4)} transfer={createLibraryTransfer(token, 4, vi.fn())} download={vi.fn()} available canRead />
    </MemoryRouter></WorkbenchTheme>);
  }

  const owner = show('test-owner', '/analysis/reports?report_id=59');
  const detail = within(await screen.findByRole('dialog', { name: report.title }));
  expect(detail.getByRole('heading', { name: report.title })).toBeVisible();
  async function finishConfirmation(modal: HTMLElement) {
    await waitFor(() => {
      if (modal.isConnected) {
        expect(modal).toHaveClass('ant-zoom-leave-active');
        // jsdom 不执行 CSS 动画，补发 rc-motion 在该环境监听的结束事件。
        fireEvent(modal, new Event('webkitAnimationEnd', { bubbles: true }));
      }
      expect(modal).not.toBeInTheDocument();
    });
  }
  async function prepareShare() {
    await user.click(detail.getByRole('button', { name: '分享' }));
    const drawer = within(await screen.findByRole('dialog', { name: '指定分享对象' }));
    await user.click(await drawer.findByRole('checkbox', { name: '接收经办' }));
    await user.click(drawer.getByRole('button', { name: '分享' }));
    const risk = within(await screen.findByRole('dialog', { name: '确认分享风险' }));
    expect(risk.getByRole('alert')).toHaveTextContent('所选人员的经营数据范围小于报告范围');
    expect(shared).toBe(false);
    return risk;
  }

  const risk = await prepareShare();
  await user.click(risk.getByRole('button', { name: '返回修改' }));
  const choices = within(screen.getByRole('dialog', { name: '指定分享对象' }));
  await user.click(choices.getByRole('button', { name: '取消' }));
  const keepEditing = await screen.findByRole('button', { name: '继续编辑' });
  const beforeContinue = keepEditing.closest<HTMLElement>('[role="dialog"]')!;
  expect(beforeContinue).toHaveTextContent('舍弃未保存的修改？');
  await user.click(keepEditing);
  await finishConfirmation(beforeContinue);
  expect(choices.getByRole('checkbox', { name: '接收经办' })).toBeChecked();
  await user.click(choices.getByRole('button', { name: '取消' }));
  const discard = await screen.findByRole('button', { name: '舍弃' });
  const beforeDiscard = discard.closest<HTMLElement>('[role="dialog"]')!;
  await user.click(discard);
  await finishConfirmation(beforeDiscard);
  expect(screen.queryByRole('dialog', { name: '指定分享对象' })).not.toBeInTheDocument();
  expect(detail.getByRole('heading', { name: report.title })).toBeVisible();
  expect(posts.map((item) => item.acknowledge_restricted)).toEqual([false]);

  const renewed = await prepareShare();
  await user.click(renewed.getByRole('button', { name: '确认分享' }));
  expect(await detail.findByText('报告已分享给所选对象。')).toBeVisible();
  expect(posts).toEqual([false, false, true].map((acknowledge_restricted) => ({
    user_ids: [6], department_ids: [], acknowledge_restricted,
  })));
  owner.unmount();

  show('test-recipient', '/analysis/reports?report_id=59');
  const projected = within(await screen.findByRole('dialog', { name: report.title }));
  expect(projected.getByText('报告包含超出当前可查范围的经营数据，本次仅显示报告信息。')).toBeVisible();
  expect(projected.queryByText(/HW-924/)).not.toBeInTheDocument();
  expect(projected.queryByRole('button', { name: '已分享给谁' })).not.toBeInTheDocument();
});

test.each(['同投影', '同量收窄', '复核失败', '往返切换', '旧导出503', '旧200后收窄', '旧200后403', '隐藏回焦'])(
  '1328 报告导出期间%s按最新回执交付或废弃', async (scenario) => {
  const detailRefresh = deferredReportResponse<Response>();
  const publicationReview = deferredReportResponse<Response>();
  const firstExport = deferredReportResponse<Response>();
  const bytes = deferredReportResponse<Blob>();
  const file = new Response(null, { headers: { 'X-Report-Projection': reportMarker } });
  const readBlob = vi.spyOn(file, 'blob').mockReturnValue(bytes.pending);
  const anchor = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: vi.fn(() => 'blob:authorized-report'), revokeObjectURL: vi.fn() }));
  const chart = { title: '合成图', unit: '件', categories: [], series: [] };
  const evidence: DocumentEvidence = { kind: 'document', document_id: 8, evidence_id: 9, filename: '合成原件.pdf',
    document_version: '1', contract_no: 'T-1', label: '合成依据', page_no: 1, bbox: [0, 0, 1, 1], text: '初次授权的原件片段' };
  const snapshot: Snapshot = { scene: 'fulfillment', business_date: '2026-12-25', generated_at: previousReport.generated_at,
    data_updated_at: null, mapping_version_id: null, ruling_version_id: null, ruling_method: null, batch_ids: [],
    source_systems: [], metrics: {}, metric_definitions: {}, rows: [], checks: [], chart, trend: chart,
    warnings: [], limitations: [], narrative: '投影核对内容', evidence_notice: null, evidence: [evidence] };
  const report = { ...previousReport, snapshot };
  let detailReads = 0;
  let exportReads = 0;
  let exportSignal: AbortSignal | null | undefined;
  let bytesReady = false;
  const reviewOrder: boolean[] = [];
  const checkPublication = ['同投影', '旧200后收窄', '旧200后403'].includes(scenario);
  const is503 = scenario === '旧导出503';
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const path = new URL(String(input), 'http://localhost').pathname;
    if (path === '/api/v1/analysis/reports') return reportList([previousReport]);
    if (path.endsWith('/reports/58')) return protectedDetail({ ...report, id: 58, title: '另一报告', snapshot: null }, alternateMarker);
    if (path.endsWith('/reports/57')) {
      detailReads += 1;
      reviewOrder.push(bytesReady);
      expect(request?.method).toBe('GET');
      expect(request?.cache).toBe('no-store');
      expect(new Headers(request?.headers).get('X-Workspace-Id')).toBe('4');
      if (detailReads === 2 && scenario !== '往返切换') return detailRefresh.pending;
      if (detailReads === 3 && checkPublication) return publicationReview.pending;
      return protectedDetail(report);
    }
    if (path.endsWith('/57/export')) {
      exportSignal = request?.signal;
      if (++exportReads === 1) return is503 ? firstExport.pending : file;
      return new Response('synthetic', { headers: { 'X-Report-Projection': reportMarker } });
    }
    throw new Error(path);
  }));
  const address = '/analysis/reports?report_id=57';
  const user = userEvent.setup();
  const pickPdf = async () => {
    await user.click(await screen.findByRole('button', { name: '导出报告' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'PDF' }));
  };
  try {
    render(<ReportHarness token="synthetic-projection-recipient" path={address}
      download={createReportDownload('synthetic-projection-recipient', 4, vi.fn())}>
      <Link to="/analysis/reports?report_id=58">打开另一个报告</Link><Link to={address}>返回原报告</Link>
    </ReportHarness>);
    await pickPdf();
    await waitFor(() => expect(exportReads).toBe(1));
    if (!is503) await waitFor(() => expect(readBlob).toHaveBeenCalledOnce());
    if (scenario === '往返切换') {
      fireEvent.click(screen.getByText('打开另一个报告'));
      expect(await screen.findByRole('heading', { name: '另一报告' })).toBeVisible();
      fireEvent.click(screen.getByText('返回原报告'));
      await screen.findByText('投影核对内容');
      await act(async () => bytes.resolve(new Blob(['old bytes'])));
      expect(exportSignal?.aborted).toBe(true);
      expect(anchor).not.toHaveBeenCalled();
      return;
    }
    if (scenario === '隐藏回焦') {
      const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
      try {
        await act(async () => fireEvent(document, new Event('visibilitychange')));
        hidden.mockReturnValue(false);
        await act(async () => fireEvent(document, new Event('visibilitychange')));
        await waitFor(() => expect(detailReads).toBe(2));
        await act(async () => detailRefresh.resolve(protectedDetail(report)));
        expect(await screen.findByText('投影核对内容')).toBeVisible();
        await act(async () => bytes.resolve(new Blob(['pre-hide bytes'])));
        expect(exportSignal?.aborted).toBe(true);
        expect(anchor).not.toHaveBeenCalled();
      } finally { hidden.mockRestore(); }
      return;
    }
    fireEvent.focus(window);
    await waitFor(() => expect(detailReads).toBe(2));
    await act(async () => fireEvent.focus(window));
    expect(detailReads).toBe(2);
    if (is503) await act(async () => firstExport.resolve(Response.json({ detail: '导出服务暂不可用' }, { status: 503 })));
    else await act(async () => {
      bytesReady = true;
      bytes.resolve(new Blob(['authorized before recheck']));
    });
    // 回执未到时不得用旧投影发布。
    expect(anchor).not.toHaveBeenCalled();
    if (scenario === '复核失败') {
      await act(async () => detailRefresh.resolve(Response.json({ detail: '无法复核当前报告' }, { status: 503 })));
      expect(await screen.findByText('无法复核当前报告')).toBeVisible();
      expect(exportSignal?.aborted).toBe(true);
      expect(anchor).not.toHaveBeenCalled();
      return;
    }
    const next = scenario === '同量收窄'
      ? { ...report, snapshot: { ...snapshot, evidence: [{ ...evidence, document_id: 10, evidence_id: 11, text: '仅剩有权原件' }] } }
      : report;
    await act(async () => detailRefresh.resolve(protectedDetail(next)));
    if (checkPublication) {
      expect(anchor).not.toHaveBeenCalled();
      await waitFor(() => expect(reviewOrder).toEqual([false, false, true]));
      await act(async () => fireEvent.focus(window));
      expect(detailReads).toBe(3);
      const refreshed = { ...report, snapshot: { ...snapshot, evidence: [] } };
      await act(async () => publicationReview.resolve(scenario === '旧200后403'
        ? Response.json({ detail: '交付前报告已撤权' }, { status: 403 })
        : protectedDetail(scenario === '旧200后收窄' ? refreshed : report)));
      if (scenario === '旧200后403') {
        expect(await screen.findByText('交付前报告已撤权')).toBeVisible();
        expect(exportSignal?.aborted).toBe(true);
        expect(anchor).not.toHaveBeenCalled();
        return;
      }
      if (scenario === '旧200后收窄') {
        await waitFor(() => expect(exportSignal?.aborted).toBe(true));
        expect(anchor).not.toHaveBeenCalled();
        expect(detailReads).toBe(3);
        return;
      }
    }
    expect(await screen.findByText('投影核对内容')).toBeVisible();
    if (scenario === '同量收窄') {
      expect(exportSignal?.aborted).toBe(true);
      expect(anchor).not.toHaveBeenCalled();
    } else if (is503) {
      expect(await screen.findByText('导出服务暂不可用')).toBeVisible();
      await pickPdf();
      await waitFor(() => expect(anchor).toHaveBeenCalledOnce());
      expect(exportReads).toBe(2);
    } else {
      await waitFor(() => expect(anchor).toHaveBeenCalledOnce());
      expect(exportReads).toBe(1);
    }
  } finally { anchor.mockRestore(); }
});

test.each(['聚焦', '定时'])('1328 报告列表在途时%s复核详情，晚到列表不恢复失权行', async (trigger) => {
  const lateList = deferredReportResponse<Response>();
  const review = deferredReportResponse<Response>();
  const timer = trackReportTimer();
  const receipts: number[] = [];
  let listReads = 0;
  let detailReads = 0;
  let listFinished = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
    const { pathname, search } = new URL(String(input), 'http://localhost');
    if (pathname === '/api/v1/analysis/reports' && search === '?limit=20&offset=0' && request?.method === 'GET') {
      listReads += 1;
      const response = await lateList.pending;
      listFinished = true;
      return response;
    }
    if (pathname === '/api/v1/analysis/reports/57' && search === '' && request?.method === 'GET') {
      detailReads += 1;
      const response = detailReads === 1
        ? Response.json({ ...previousReport, snapshot: null, data_notice: '列表未返回时的详情' })
        : await review.pending;
      receipts.push(response.status);
      return response;
    }
    throw new Error('Unexpected report request');
  }));
  try {
    render(<ReportHarness token="synthetic-slow-report-list" path="/analysis/reports?report_id=57" />);
    expect(await screen.findByText('列表未返回时的详情')).toBeVisible();
    await act(async () => {});
    expect(receipts).toEqual([200]);
    expect(detailReads).toBe(1);
    expect(listReads).toBe(1);
    expect(listFinished).toBe(false);
    expect(timer.count()).toBe(1);
    await act(async () => { if (trigger === '聚焦') fireEvent.focus(window); else timer.expire(); });
    await waitFor(() => expect(detailReads).toBe(2));
    expect(listReads).toBe(1);
    expect(listFinished).toBe(false);
    await act(async () => review.resolve(Response.json({ detail: '详情独立复核已撤权' }, { status: 403 })));
    expect(await screen.findByText('详情独立复核已撤权')).toBeVisible();
    await act(async () => lateList.resolve(reportList([previousReport])));
    expect(screen.queryByText('列表未返回时的详情')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();
    expect(detailReads).toBe(2);
    expect(receipts).toEqual([200, 403]);
  } finally { timer.restore(); }
});

test.each([{ trigger: '聚焦', deleteStatus: 204 }, { trigger: '定时', deleteStatus: 403 }])(
  '报告 A 删除悬挂时 B 仍用$trigger发现撤回，A 的迟到 $deleteStatus 不能影响返航', async ({ trigger, deleteStatus }) => {
    const remove = deferredReportResponse<Response>();
    const denied = deferredReportResponse<Response>();
    const timer = trackReportTimer();
    const ownerReport = { ...previousReport, id: 58, title: '自己拥有的报告', can_share: true };
    const owned = '/analysis/reports?report_id=58';
    const shared = '/analysis/reports?report_id=57';
    let ownerReads = 0;
    let sharedReads = 0;
    let deleteCalls = 0;
    let deleteFinished = false;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, request?: RequestInit) => {
      const { pathname, search } = new URL(String(input), 'http://localhost');
      if (pathname === '/api/v1/analysis/reports' && request?.method === 'GET') return reportList([ownerReport, previousReport]);
      if (pathname === '/api/v1/analysis/reports/58') {
        if (request?.method === 'DELETE' && search === '?confirm=true') {
          deleteCalls += 1;
          const response = await remove.pending;
          deleteFinished = true;
          return response;
        }
        if (request?.method === 'GET' && !search) {
          ownerReads += 1;
          return Response.json({ ...ownerReport, snapshot: null, data_notice: '当前自己的报告' });
        }
      }
      if (pathname === '/api/v1/analysis/reports/57' && request?.method === 'GET' && !search) {
        sharedReads += 1;
        return sharedReads === 1 ? Response.json({ ...previousReport, snapshot: null, data_notice: '接收方当前报告' }) : denied.pending;
      }
      throw new Error('Unexpected scoped report request');
    }));
    try {
      const user = userEvent.setup();
      render(<ReportHarness token="synthetic-report-scope" path={owned}>
        <Link to={shared}>打开接收报告</Link><Link to={owned}>回到自己的报告</Link><CurrentAddress />
      </ReportHarness>);
      await user.click(await screen.findByRole('button', { name: '删除报告' }));
      const confirm = within(await screen.findByRole('dialog', { name: '删除报告' })).getByRole('button', { name: '确认删除' });
      fireEvent.click(confirm);
      fireEvent.click(confirm);
      await waitFor(() => expect(deleteCalls).toBe(1));
      fireEvent.click(screen.getByText('打开接收报告'));
      expect(await screen.findByText('接收方当前报告')).toBeVisible();
      expect(sharedReads).toBe(1);
      expect(deleteFinished).toBe(false);
      await act(async () => { if (trigger === '聚焦') fireEvent.focus(window); else timer.expire(); });
      await waitFor(() => expect(sharedReads).toBe(2));
      expect(deleteFinished).toBe(false);
      await act(async () => denied.resolve(Response.json({ detail: '接收报告已撤回' }, { status: 403 })));
      expect(await screen.findByText('接收报告已撤回')).toBeVisible();
      expect(screen.queryByText('接收方当前报告')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: previousReport.title })).not.toBeInTheDocument();

      fireEvent.click(screen.getByText('回到自己的报告'));
      expect(await screen.findByText('当前自己的报告')).toBeVisible();
      const currentOwnerReads = ownerReads;
      await act(async () => remove.resolve(deleteStatus === 204 ? new Response(null, { status: 204 })
        : Response.json({ detail: '离开前的删除已被拒绝' }, { status: 403 })));
      expect(deleteFinished).toBe(true);
      expect(ownerReads).toBe(currentOwnerReads);
      expect(sharedReads).toBe(2);
      expect(deleteCalls).toBe(1);
      expect(screen.getByLabelText('当前地址')).toHaveTextContent(owned);
      expect(screen.getByText('当前自己的报告')).toBeVisible();
      expect(screen.queryByText('离开前的删除已被拒绝')).not.toBeInTheDocument();
    } finally { timer.restore(); }
  });
