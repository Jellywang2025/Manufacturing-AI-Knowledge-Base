import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
// 先加载映射页及其画布依赖，避免首次编译模块占用界面等待时间。
// 仍由 App 走实际路由，每个用例独立读取当前身份、版本和权限。
import '../src/features/ontology/open/OpenOntologyPage';

type Reply = (url: URL, options?: RequestInit) => Response | Promise<Response>;

function LocationProbe() {
  return <output aria-label="工作台测试地址">{useLocation().search}</output>;
}

function open(path: string, permissions: string[], reply: Reply, fde = false, currentPermissions = () => permissions,
  trackLocation = false, replacement?: string) {
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: fde ? null : 9, username: '合成履历审阅人', is_fde_admin: fde,
      data_scope: 'ALL', permissions: currentPermissions(),
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([
      { id: 2, code: 'isolated', name: '隔离合成厂' }, { id: 9, code: 'selected', name: '目标合成厂' },
    ]);
    return reply(url, options);
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'synthetic-history-security');
  render(<MemoryRouter initialEntries={[path]}><App />{trackLocation && <LocationProbe />}
    {replacement && <Link to={replacement}>替换恢复地址</Link>}</MemoryRouter>);
  return fetch;
}

const notFound = () => Response.json({ detail: '当前范围内没有这条记录' }, { status: 404 });
const itemPage = (items: unknown[]) => Response.json({ items, total: items.length, offset: 0, limit: 20 });
const day = '2026-12-01T00:00:00Z';

test.each([
  ['分类', '/history?history.category=audit&history.q=retained', 'knowledge:read'],
  ['有排序的分类', '/history?history.category=audit&history.sort=created_at%3Aasc', 'knowledge:read'],
  ['子类', '/history?history.category=business&history.kind=report', 'knowledge:read'],
  ['记录', '/history?history.category=business&history.record=report&history.id=7', 'knowledge:read'],
  ['映射版本', '/history?history.category=mappings&history.record=mapping_version&history.id=7', 'ontology:object:read'],
  ['对象版本', '/history?history.category=mappings&history.record=object_version&history.id=7&history.parent=2', 'ontology:mapping:read'],
  ['越权读代付', '/history?history.category=business&history.kind=otc_bank_claim', 'otc:commitment:read'],
  ['越权读改期', '/history?history.category=business&history.kind=otc_commitment_reschedule', 'otc:claim:read'],
  ['模块记录', '/analysis/reports?history.panel=1&history.record=audit&history.id=51', 'analytics:report:read'],
])('显式无权历史目标保留地址且拒绝替代查询：%s', async (_label, path, permission) => {
  const requests: string[] = [];
  open(path, [permission], (url) => {
    if (url.pathname.includes('/history') || url.pathname.includes('/audit-logs')
      || /^\/api\/v1\/analysis\/reports\/\d+$/.test(url.pathname)) requests.push(url.pathname);
    return notFound();
  }, false, undefined, true);

  expect(await screen.findByText('403', { exact: true })).toBeVisible();
  expect(screen.getByLabelText('工作台测试地址')).toHaveTextContent(path.slice(path.indexOf('?')));
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: '历史台账' })).not.toBeInTheDocument();
  expect(requests).toEqual([]);
});

test('全站历史按精确签字版本对比同名口径的候选编号和公式', async () => {
  open('/history?history.record=metric_version&history.id=7&history.parent=4', ['ontology:ruling:read'], (url) => {
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
    if (url.pathname + url.search !== '/api/v1/ontology/metrics/4/versions?version_id=7') return notFound();
    return Response.json([{ id: 7, version: 2, definition: '净回款', old_definition: '净回款',
      candidate: 'net_amount', expression: 'sum(payment_amount,payment_date)',
      previous_candidate: 'positive_receipts', previous_expression: 'sum_positive(payment_amount,payment_date)' }]);
  });
  const drawer = await screen.findByRole('dialog', { name: '指标签字版本详情' });
  await waitFor(() => {
    expect(drawer).toHaveTextContent('positive_receipts');
    expect(drawer).toHaveTextContent('net_amount');
    expect(drawer).toHaveTextContent('sum_positive(payment_amount,payment_date)');
    expect(drawer).toHaveTextContent('sum(payment_amount,payment_date)');
  });
});

test('仅可读业务对象时，映射版本对比地址不会发起映射请求', async () => {
  const requests: string[] = [];
  open('/history?history.category=mappings&history.before=7&history.after=8&history.compare=1',
    ['ontology:object:read'], (url) => {
      if (url.pathname.includes('/ontology/mappings/')) requests.push(url.pathname);
      return itemPage([]);
    });
  expect(await screen.findByText(/映射对比参数无效/)).toBeVisible();
  expect(requests).toEqual([]);
});

test('协商改期历史严格匹配承诺编号和改期编号', async () => {
  const path = '/history?history.record=otc_commitment_reschedule&history.id=7&history.parent=4';
  open(path, ['otc:commitment:read'], (url) => {
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
    if (url.pathname === '/api/v1/otc/commitments/4') return Response.json({
      id: 4, contract_no: 'HX-HT-DELIVERY', sales_order_no: 'HX-SO-DELIVERY', reschedules: [
        { id: 4, evidence_reference: '其他协商依据' },
        { id: 7, evidence_reference: '目标改期依据', old_customer_promised_receipt_date: '2026-12-21',
          new_customer_promised_receipt_date: '2026-12-27' },
      ],
    });
    return notFound();
  });
  const drawer = await screen.findByRole('dialog', { name: '协商改期详情' });
  await waitFor(() => expect(drawer).toHaveTextContent('目标改期依据'));
  expect(drawer).toHaveTextContent('2026-12-21');
  expect(drawer).toHaveTextContent('2026-12-27');
  expect(drawer).not.toHaveTextContent('其他协商依据');
});

test('显式无权历史目标取消上一条详情，晚到响应不重开抽屉', async () => {
  const audit = '/api/v1/system/audit-logs';
  const target = '/history?history.category=business&history.record=report&history.id=7';
  const requests: string[] = [];
  let resolveDetail!: (response: Response) => void;
  let requestSignal: AbortSignal | null | undefined;
  const pendingDetail = new Promise<Response>((resolve) => { resolveDetail = resolve; });
  open('/history?history.category=audit&history.record=audit&history.id=51', ['system:audit:read', 'knowledge:read'],
    (url, options) => {
      if (url.pathname === audit) {
        requests.push(url.pathname);
        return Response.json([], { headers: { 'X-Total-Count': '0' } });
      }
      if (url.pathname === audit + '/51') {
        requests.push(url.pathname);
        requestSignal = options?.signal;
        return pendingDetail;
      }
      if (url.pathname.includes('/history') || /^\/api\/v1\/analysis\/reports\/\d+$/.test(url.pathname)) {
        requests.push(url.pathname);
      }
      return notFound();
    }, false, undefined, true, target);

  try {
    await screen.findByRole('dialog', { name: '审计日志详情' });
    await waitFor(() => expect([...requests].sort()).toEqual([audit, audit + '/51']));
    await userEvent.setup().click(screen.getByRole('link', { name: '替换恢复地址' }));
    expect(await screen.findByText('403', { exact: true })).toBeVisible();
    expect(requestSignal?.aborted).toBe(true);
    await act(async () => {
      resolveDetail(Response.json({ id: 51, action_label: '晚到的审计旧值', diff: null }));
    });
    expect(screen.getByLabelText('工作台测试地址')).toHaveTextContent(target.slice(target.indexOf('?')));
    expect(screen.queryByText('晚到的审计旧值')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect([...requests].sort()).toEqual([audit, audit + '/51']);
  } finally {
    resolveDetail(notFound());
  }
});

test('复审隔离当前业务报告缓存，历史首次打开等待本次授权', async () => {
  const path = '/api/v1/analysis/reports';
  const report = { id: 7, title: '当前业务已缓存的共享报告', scene: 'fulfillment', generated_at: day,
    saved_at: day, can_share: false };
  let reads = 0;
  let reject!: (response: Response) => void;
  const renewed = new Promise<Response>((resolve) => { reject = resolve; });
  open('/analysis/reports', ['analytics:report:read'], (url) => {
    if (url.pathname === path) return Response.json([report], { headers: { 'X-Total-Count': '1' } });
    if (url.pathname === path + '/7') {
      reads += 1;
      return reads === 1 ? Response.json({ ...report, snapshot: null, data_notice: '已查阅报告内容' }) : renewed;
    }
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([{
      id: 7, kind: 'report', category: 'business', title: '共享历史记录', status: 'fulfillment',
      created_at: day, actor_id: 17, parent_id: null,
    }]);
    return notFound();
  });
  const user = userEvent.setup();
  try {
    await user.click(await screen.findByRole('button', { name: report.title }));
    expect(await screen.findByText('已查阅报告内容')).toBeVisible();
    expect(reads).toBe(1);
    await user.click(screen.getByRole('tab', { name: '历史记录' }));
    await user.click(await screen.findByRole('button', { name: '查看 共享历史记录' }));
    const detail = within(await screen.findByRole('dialog', { name: '已保存报告详情' }));
    await waitFor(() => expect(reads).toBe(2));
    expect(detail.queryByText(report.title)).not.toBeInTheDocument();
    expect(detail.queryByRole('link', { name: '前往业务页面' })).not.toBeInTheDocument();
    await act(async () => { reject(Response.json({ detail: '报告分享已撤回' }, { status: 403 })); });
    expect(await detail.findByText('报告分享已撤回')).toBeVisible();
    expect(detail.queryByText(report.title)).not.toBeInTheDocument();
  } finally {
    reject(notFound());
  }
});

test.each(['allow', 'deny', 'late'] as const)('历史引用原页加载后复核整答与引用，处理 %s', async (outcome) => {
  const request = '/api/v1/knowledge/spaces/4/questions/7';
  const sourcePath = '/api/v1/knowledge/documents/8/preview';
  const source = { id: 31, document_id: 8, filename: '第一份合成依据.pdf', page_no: 2,
    bbox: [0.1, 0.2, 0.3, 0.4], excerpt: '第一份合成依据摘录', preview_url: sourcePath + '?page=2' };
  const other = { ...source, id: 32, document_id: 9, filename: '可撤权的第二份合成依据.pdf' };
  const answer = (text: string) => Response.json({
    id: 7, question: '该批实际签收多少件？', answer: text, citations: [source, other],
  });
  let reads = 0;
  let previews = 0;
  let citationReads = 0;
  let release!: (value: Response) => void;
  const delayed = new Promise<Response>((resolve) => { release = resolve; });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:synthetic-history-proof'; }
    static revokeObjectURL() {}
  });
  open('/history?history.category=business&history.kind=question&history.record=question&history.id=7&history.parent=4',
    ['knowledge:read'], (url) => {
      if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
      if (url.pathname === request) {
        reads += 1;
        if (reads === 3) return delayed;
        return answer(reads > 3 ? '关闭后从服务端再次验证的答案' : '依赖第二份资料的原回答');
      }
      if (url.pathname === request + '/citations/31') {
        citationReads += 1;
        return Response.json(source);
      }
      if (url.pathname === sourcePath) {
        previews += 1;
        return new Response(new Uint8Array([137, 80, 78, 71]), {
          headers: { 'Content-Type': 'image/png', 'X-Page-Count': '3' },
        });
      }
      return notFound();
    });
  const user = userEvent.setup();
  try {
    await user.click(await screen.findByRole('button', { name: /第一份合成依据\.pdf/ }));
    await waitFor(() => expect(reads).toBe(3));
    expect(screen.queryByText('依赖第二份资料的原回答')).not.toBeInTheDocument();
    expect(screen.queryByText('第一份合成依据摘录')).not.toBeInTheDocument();
    if (outcome === 'late') {
      const citation = screen.getByRole('dialog', { name: '引用证据' });
      await user.click(within(citation).getByRole('button', { name: '关闭引用证据' }));
      expect(await screen.findByText('关闭后从服务端再次验证的答案')).toBeVisible();
      await act(async () => { release(answer('晚到的旧答案')); });
      expect(screen.queryByText('晚到的旧答案')).not.toBeInTheDocument();
      expect(screen.queryByRole('dialog', { name: '引用证据' })).not.toBeInTheDocument();
    } else if (outcome === 'deny') {
      await act(async () => { release(Response.json({ detail: '依赖资料的阅读授权已变更' }, { status: 404 })); });
      expect(await screen.findByText('依赖资料的阅读授权已变更')).toBeVisible();
      expect(screen.queryByText('依赖第二份资料的原回答')).not.toBeInTheDocument();
      expect(screen.queryByRole('dialog', { name: '引用证据' })).not.toBeInTheDocument();
    } else {
      await act(async () => { release(answer('两份资料复核通过后的回答')); });
      expect(await screen.findByText('两份资料复核通过后的回答')).toBeVisible();
      expect(await screen.findByText('第一份合成依据摘录')).toBeVisible();
      expect(citationReads).toBe(2);
      expect(previews).toBe(1);
    }
  } finally {
    release(notFound());
  }
});

test.each(['focus', 'visibilitychange'] as const)('切回历史问答时清除已撤权的整答与原页，事件 %s', async (event) => {
  const request = '/api/v1/knowledge/spaces/4/questions/7';
  const preview = '/api/v1/knowledge/documents/8/preview';
  const source = { id: 31, document_id: 8, filename: '当前合成依据.pdf', page_no: 1,
    bbox: [0.1, 0.2, 0.3, 0.4], excerpt: '当前合成依据摘录', preview_url: preview + '?page=1' };
  const other = { ...source, id: 32, document_id: 9, filename: '在另一会话撤权的依据.pdf' };
  const answer = { id: 7, question: '该批签收多少件？', answer: '由两份资料核对的整答', citations: [source, other] };
  let reads = 0;
  let release!: (value: Response) => void;
  const delayed = new Promise<Response>((resolve) => { release = resolve; });
  let visibility: DocumentVisibilityState = 'visible';
  const getVisibility = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:synthetic-history-resume'; }
    static revokeObjectURL() {}
  });
  open('/history?history.category=business&history.kind=question&history.record=question&history.id=7&history.parent=4',
    ['knowledge:read'], (url) => {
      if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
      if (url.pathname === request) {
        reads += 1;
        return reads <= 3 ? Response.json(answer) : delayed;
      }
      if (url.pathname === request + '/citations/31') return Response.json(source);
      if (url.pathname === preview) return new Response(new Uint8Array([137, 80, 78, 71]), {
        headers: { 'Content-Type': 'image/png', 'X-Page-Count': '1' },
      });
      return notFound();
    });
  const user = userEvent.setup();
  try {
    await user.click(await screen.findByRole('button', { name: /当前合成依据\.pdf/ }));
    expect(await screen.findByText('当前合成依据摘录')).toBeVisible();
    expect(reads).toBe(3);
    if (event === 'visibilitychange') {
      visibility = 'hidden';
      await act(async () => { document.dispatchEvent(new Event(event)); });
      expect(reads).toBe(3);
    }
    visibility = 'visible';
    await act(async () => { (event === 'focus' ? window : document).dispatchEvent(new Event(event)); });
    expect(reads).toBe(4);
    expect(screen.queryByRole('dialog', { name: '引用证据' })).not.toBeInTheDocument();
    expect(screen.queryByText(answer.answer)).not.toBeInTheDocument();
    expect(screen.queryByText(source.excerpt)).not.toBeInTheDocument();
    await act(async () => { release(Response.json({ detail: '另一份依据的权限已收回' }, { status: 404 })); });
    expect(await screen.findByText('另一份依据的权限已收回')).toBeVisible();
    expect(screen.queryByText(answer.answer)).not.toBeInTheDocument();
  } finally {
    release(notFound());
    getVisibility.mockRestore();
  }
});

test.each(['focus', 'visibilitychange'] as const)('切回含问答的历史列表时清理旧行、总数和晚到结果，事件 %s', async (event) => {
  const path = '/api/v1/workspaces/9/history';
  const question = { category: 'business', kind: 'question', title: '已撤权的历史问题', id: 7,
    created_at: day, status: 'answered', parent_id: 4, actor_id: 17 };
  const oldRecord = () => Response.json({ items: [question], total: 41, offset: 20, limit: 20 });
  const pending: Array<{ resolve: (value: Response) => void; signal?: AbortSignal | null }> = [];
  const visible = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  let reads = 0;
  const start = '/history?history.category=business&history.kind=question&history.page=2&history.q=历史';
  open(start, ['knowledge:read'], (url, options) => {
    if (url.pathname !== path) return notFound();
    expect(url.searchParams.get('offset')).toBe('20');
    expect(url.searchParams.get('q')).toBe('历史');
    reads += 1;
    if (reads === 1) return oldRecord();
    return new Promise<Response>((resolve) => pending.push({ resolve, signal: options?.signal }));
  });
  const destination = event === 'focus' ? window : document;
  const table = () => document.querySelector('[data-history-results="business"]');
  try {
    expect(await screen.findByText(question.title)).toBeVisible();
    expect(table()).toHaveAttribute('data-total', '41');
    await act(async () => { destination.dispatchEvent(new Event(event)); });
    expect(reads).toBe(2);
    expect(screen.queryByText(question.title)).not.toBeInTheDocument();
    expect(table()).not.toHaveAttribute('data-total');
    await act(async () => { destination.dispatchEvent(new Event(event)); });
    expect(reads).toBe(3);
    expect(pending[0].signal?.aborted).toBe(true);
    await act(async () => { pending[1].resolve(itemPage([])); });
    await waitFor(() => expect(table()).toHaveAttribute('data-total', '0'));
    await act(async () => { pending[0].resolve(oldRecord()); });
    expect(screen.queryByRole('button', { name: /查看 已撤权/ })).not.toBeInTheDocument();
    expect(table()).toHaveAttribute('data-total', '0');
  } finally {
    pending.forEach(({ resolve }) => resolve(itemPage([])));
    visible.mockRestore();
  }
});

test('详情被撤权时重新读取同空间问答历史的列表和总数', async () => {
  const topic = { category: 'business', kind: 'question', title: '未复权的历史问题', id: 7,
    created_at: day, status: 'answered', parent_id: 4, actor_id: 17 };
  let calls = 0;
  open('/history?history.category=business&history.kind=question', ['knowledge:read'], (url) => {
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage(++calls === 1 ? [topic] : []);
    return notFound();
  });
  await userEvent.setup().click(await screen.findByRole('button', { name: '查看 未复权的历史问题' }));
  expect(await screen.findByText('当前范围内没有这条记录')).toBeVisible();
  await waitFor(() => expect(document.querySelector('[data-history-results="business"]')).toHaveAttribute('data-total', '0'));
  expect(screen.queryByText(topic.title)).not.toBeInTheDocument();
  expect(calls).toBe(2);
});

test.each([
  { kind: 'report', category: 'business', parent: undefined, permission: 'analytics:report:read', event: 'focus',
    endpoint: '/analysis/reports/7', dialog: '已保存报告详情', oldText: '已撤回分享的履约报告',
    restored: '重新授权后取得的履约报告', payload: (text: string) => ({ id: 7, title: text, scene: 'fulfillment', saved_at: day }) },
  { kind: 'form_entry', category: 'supplements', parent: 2, permission: 'ontology:object:read', event: 'focus',
    endpoint: '/ontology/forms/2/entries/7', dialog: '表单补录详情', oldText: '已撤权的发票复核记录',
    restored: '复权后的发票复核记录', payload: (text: string) => ({ id: 7, object_id: 2, values: { note: text } }) },
  { kind: 'metric_spec', category: 'rulings', parent: undefined, permission: 'ontology:ruling:read', event: 'visibilitychange',
    endpoint: '/ontology/metrics/specs/7', dialog: '指标声明详情', oldText: '已撤权的签约额定义',
    restored: '复权后的签约额定义', payload: (text: string) => ({ id: 7, label: text }) },
  { kind: 'otc_bank_claim', category: 'business', parent: 4, permission: 'otc:claim:read', event: 'focus',
    endpoint: '/otc/bank-receipts/4/claims', dialog: '代付拆单认领详情', oldText: '已撤权的代付分摊',
    restored: '复权后的代付分摊', payload: (text: string) => [{ id: 7, receipt_id: 4, allocations: [
      { contract_no: text, amount: '300000.00', source_batch_id: 2, source_record_no: 'HX-HT-CASH-A' },
    ] }] },
  { kind: 'report_share', category: 'business', parent: 17, permission: 'analytics:report:read', event: 'visibilitychange',
    endpoint: '/analysis/reports/17/share-history', dialog: '报告分享记录详情', oldText: '已撤权分享明细',
    restored: '重新授权后的分享明细', payload: (text: string) => [{ id: 7, action: 'analytics.report.share',
      created_at: day, diff: { before: { name: text }, after: {} } }] },
  { kind: 'ocr_calibration', category: 'supplements', parent: 8, permission: 'knowledge:read', event: 'focus',
    endpoint: '/knowledge/documents/8/calibration-logs', dialog: 'OCR 校准详情', oldText: '已撤权的原件字段',
    restored: '复权后取得的原件字段', payload: (text: string) => [{ id: 7, field: text, created_at: day }] },
] as const)('切回历史重验 $kind 的精确记录，清除旧详情并允许授权恢复', async (entry) => {
  const params = new URLSearchParams({ 'history.category': entry.category, 'history.kind': entry.kind,
    'history.record': entry.kind, 'history.id': '7' });
  if (entry.parent) params.set('history.parent', String(entry.parent));
  const pending: Array<{ resolve: (value: Response) => void; signal?: AbortSignal | null }> = [];
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  let attempts = 0;
  let lists = 0;
  open('/history?' + params, [entry.permission], (url, options) => {
    if (url.pathname === '/api/v1/workspaces/9/history') {
      lists += 1;
      return itemPage([]);
    }
    if (url.pathname !== '/api/v1' + entry.endpoint) return notFound();
    if (entry.kind === 'report_share') expect(url.searchParams.get('event_id')).toBe('7');
    if (entry.kind === 'ocr_calibration') expect(url.searchParams.get('log_id')).toBe('7');
    attempts += 1;
    if (attempts === 1) return Response.json(entry.payload(entry.oldText));
    return new Promise<Response>((resolve) => pending.push({ resolve, signal: options?.signal }));
  });
  const target = entry.event === 'focus' ? window : document;
  const reenter = () => act(async () => { target.dispatchEvent(new Event(entry.event)); });
  const current = () => screen.getByRole('dialog', { name: entry.dialog });
  const drawer = () => within(current());
  try {
    await screen.findByRole('dialog', { name: entry.dialog });
    await waitFor(() => expect(current()).toHaveTextContent(entry.oldText));
    expect(drawer().getByRole('link', { name: '前往业务页面' })).toBeVisible();
    await reenter();
    expect(attempts).toBe(2);
    expect(current()).not.toHaveTextContent(entry.oldText);
    expect(drawer().queryByRole('link', { name: '前往业务页面' })).not.toBeInTheDocument();
    await reenter();
    expect(attempts).toBe(3);
    expect(pending[0].signal?.aborted).toBe(true);
    const status = entry.kind === 'ocr_calibration' ? 404 : 403;
    await act(async () => { pending[1].resolve(Response.json({ detail: '资料授权已收回' }, { status })); });
    expect(await drawer().findByText('资料授权已收回')).toBeVisible();
    await waitFor(() => expect(lists).toBe(4));
    expect(attempts).toBe(3);
    await act(async () => { pending[0].resolve(Response.json(entry.payload(entry.oldText))); });
    expect(current()).not.toHaveTextContent(entry.oldText);
    expect(drawer().queryByRole('link', { name: '前往业务页面' })).not.toBeInTheDocument();
    await reenter();
    await act(async () => { pending[2].resolve(Response.json(entry.payload(entry.restored))); });
    await waitFor(() => expect(current()).toHaveTextContent(entry.restored));
    expect(drawer().getByRole('link', { name: '前往业务页面' })).toBeVisible();
    expect(attempts).toBe(4);
  } finally {
    pending.forEach(({ resolve }) => resolve(notFound()));
    visibility.mockRestore();
  }
});

test('切回映射对比时独立复核两份旧版本并撤下旧差异与恢复链接', async () => {
  const replies: Array<{ id: number; resolve: (value: Response) => void }> = [];
  const version = (id: number) => ({ id, yaml: `合成版本 ${id}`, draft: {}, created_at: day, created_by: 17 });
  const requests = new Map<number, number>();
  open('/history?history.category=mappings&history.before=7&history.after=8&history.compare=1',
    ['ontology:mapping:read', 'ontology:mapping:activate'], (url) => {
      if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
      const suffix = url.pathname.match(/\/ontology\/mappings\/versions\/(7|8)$/)?.[1];
      if (!suffix) return notFound();
      const id = Number(suffix);
      const count = (requests.get(id) ?? 0) + 1;
      requests.set(id, count);
      if (count === 1) return Response.json(version(id));
      return new Promise<Response>((resolve) => replies.push({ id, resolve }));
    });
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  try {
    expect(await screen.findByRole('region', { name: '变更对比' })).toBeVisible();
    expect(await screen.findByRole('link', { name: '恢复版本 7 为草稿' })).toBeVisible();
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(Array.from(requests.values())).toEqual([2, 2]);
    expect(screen.queryByRole('region', { name: '变更对比' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '恢复版本 7 为草稿' })).not.toBeInTheDocument();
    await act(async () => {
      replies.forEach(({ id, resolve }) => resolve(id === 7 ? notFound() : Response.json(version(id))));
    });
    expect(await screen.findByText('当前范围内没有这条记录')).toBeVisible();
    expect(screen.queryByRole('link', { name: '恢复版本 8 为草稿' })).not.toBeInTheDocument();
  } finally {
    replies.forEach(({ resolve }) => resolve(notFound()));
    visibility.mockRestore();
  }
});

const mappingApi = '/api/v1/ontology/mappings';
const mappingGrants = ['ontology:mapping:read', 'ontology:mapping:activate'];
const mappingVersion = (id: number, path: string) => ({ id, created_at: day, created_by: 17,
  yaml: `来源: 合成生效版本 ${id}`, draft: { enabled_paths: [path], bindings: [], joins: [] } });

function mappingRequest(url: URL) {
  switch (url.pathname) {
    case mappingApi + '/templates': return Response.json({ objects: [], paths: [
      { code: 'direct', name: '直接合同' }, { code: 'framework', name: '框架合同' },
    ] });
    case mappingApi + '/sources': return Response.json([]);
    case mappingApi + '/versions': return Response.json([mappingVersion(8, 'direct'), mappingVersion(7, 'framework')]);
    case mappingApi + '/validate': return Response.json({
      valid: true, coverage: { mapped: 0, required: 0 }, issues: [], allocation_count: 0,
    });
    default: return notFound();
  }
}

async function expectMappingPageOpened() {
  expect(await screen.findByText('对象与表映射', { selector: 'h1' })).toBeVisible();
}

test('当前业务生效记录的单版、两版和恢复权限跟随最新读取', async () => {
  const waiting: Array<{ id: number; resolve: (response: Response) => void }> = [];
  let pause = false;
  open('/data/mapping', mappingGrants, (url, options) => {
    if (url.pathname === mappingApi + '/versions/7' || url.pathname === mappingApi + '/versions/8') {
      expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('9');
      const id = Number(url.pathname.split('/').at(-1));
      if (pause) return new Promise<Response>((resolve) => waiting.push({ id, resolve }));
      return Response.json(mappingVersion(id, id === 7 ? 'framework' : 'direct'));
    }
    return mappingRequest(url);
  });
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const user = userEvent.setup();
  const drawer = () => within(screen.getByRole('dialog', { name: '生效记录' }));
  try {
    await expectMappingPageOpened();
    await user.click(await screen.findByRole('button', { name: '生效记录' }));
    expect(await drawer().findByText('来源: 合成生效版本 8')).toBeVisible();
    expect(await drawer().findByRole('button', { name: '恢复为草稿' })).toBeVisible();
    await user.selectOptions(drawer().getByLabelText('选择对比版本'), '7');
    expect(await drawer().findByRole('region', { name: '变更对比' })).toBeVisible();
    pause = true;
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(drawer().queryByRole('region', { name: '变更对比' })).not.toBeInTheDocument();
    expect(drawer().queryByRole('button', { name: '恢复为草稿' })).not.toBeInTheDocument();
    await waitFor(() => expect(waiting.map(({ id }) => id).sort()).toEqual([7, 8]));
    await act(async () => { waiting.find(({ id }) => id === 8)?.resolve(Response.json(mappingVersion(8, 'direct'))); });
    expect(drawer().queryByText('来源: 合成生效版本 8')).not.toBeInTheDocument();
    expect(drawer().queryByRole('button', { name: '恢复为草稿' })).not.toBeInTheDocument();
    await act(async () => { waiting.find(({ id }) => id === 7)?.resolve(notFound()); });
    expect(await drawer().findByText('当前范围内没有这条记录')).toBeVisible();
    expect(drawer().queryByRole('button', { name: '恢复为草稿' })).not.toBeInTheDocument();
    pause = false;
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
    expect(await drawer().findByRole('region', { name: '变更对比' })).toBeVisible();
    expect(await drawer().findByRole('button', { name: '恢复为草稿' })).toBeVisible();
  } finally {
    waiting.forEach(({ resolve }) => resolve(notFound()));
    visibility.mockRestore();
  }
});

test.each(['version', 'activate', 'peer'] as const)('确认恢复草稿前重验版本和权限，收回 %s 时保留未保存草稿', async (withdrawn) => {
  let revoked = false;
  let targetReads = 0;
  let writes = 0;
  const address = '/data/mapping?history.restore=7' + (withdrawn === 'peer' ? '&history.restorePeer=6' : '');
  open(address, mappingGrants, (url, options) => {
    if (url.pathname === mappingApi + '/versions' && options?.method === 'POST') writes += 1;
    if (url.pathname === mappingApi + '/versions/8') return Response.json(mappingVersion(8, 'direct'));
    if (url.pathname === mappingApi + '/versions/6') {
      return revoked && withdrawn === 'peer' ? notFound() : Response.json(mappingVersion(6, 'direct'));
    }
    if (url.pathname === mappingApi + '/versions/7') {
      targetReads += 1;
      if (revoked && withdrawn === 'version') return notFound();
      return Response.json(mappingVersion(7, 'framework'));
    }
    return mappingRequest(url);
  }, false, () => revoked && withdrawn === 'activate' ? ['ontology:mapping:read'] : mappingGrants);
  const user = userEvent.setup();
  await expectMappingPageOpened();
  const direct = await screen.findByRole('checkbox', { name: '直接合同' });
  const framework = screen.getByRole('checkbox', { name: '框架合同' });
  await user.click(framework);
  await user.click(await screen.findByRole('button', { name: '恢复为草稿' }));
  const discard = await screen.findByRole('button', { name: /^舍弃$/ });
  const before = targetReads;
  revoked = true;
  await user.click(discard);
  await waitFor(() => expect(targetReads).toBeGreaterThan(before));
  expect(direct).toBeChecked();
  expect(framework).toBeChecked();
  expect(writes).toBe(0);
  const panel = screen.getByRole('region', { name: '恢复历史映射' });
  expect(await within(panel).findByRole('alert')).toBeVisible();
  expect(within(panel).queryByRole('button', { name: '恢复为草稿' })).not.toBeInTheDocument();
});

test('复审切至历史页签取消待授权恢复，晚到版本不覆盖草稿或地址', async () => {
  let request: RequestInit | undefined;
  let release!: (response: Response) => void;
  const delayed = new Promise<Response>((resolve) => { release = resolve; });
  let hold = false;
  open('/data/mapping?history.restore=7&history.q=保留查询', mappingGrants, (url, options) => {
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
    if (url.pathname === mappingApi + '/versions/7') {
      if (!hold) return Response.json(mappingVersion(7, 'framework'));
      request = options;
      return delayed;
    }
    if (url.pathname === mappingApi + '/versions/8') return Response.json(mappingVersion(8, 'direct'));
    return mappingRequest(url);
  }, false, () => mappingGrants, true);
  const user = userEvent.setup();
  try {
    await expectMappingPageOpened();
    expect(await screen.findByRole('checkbox', { name: '直接合同' })).toBeChecked();
    const recovery = within(screen.getByRole('region', { name: '恢复历史映射' }));
    const restore = await recovery.findByRole('button', { name: /^恢复为草稿$/ });
    hold = true;
    await user.click(restore);
    await waitFor(() => expect(request).toBeDefined());
    const tab = screen.getByRole('tab', { name: '历史记录' });
    await user.click(tab);
    expect(tab).toHaveAttribute('aria-selected', 'true');
    const address = screen.getByLabelText('工作台测试地址');
    const selectedUrl = address.textContent;
    await act(async () => { release(Response.json(mappingVersion(7, 'framework'))); });
    expect(request?.signal?.aborted).toBe(true);
    expect(tab).toHaveAttribute('aria-selected', 'true');
    expect(address).toHaveTextContent(selectedUrl ?? '');
    hold = false;
    await user.click(screen.getByRole('tab', { name: '当前业务' }));
    expect(await screen.findByRole('checkbox', { name: '直接合同' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '框架合同' })).not.toBeChecked();
  } finally {
    release(notFound());
  }
});

test('复审重新打开映射生效记录选最新版本，刷新后保留主动选中的精确版本', async () => {
  let latest = 8;
  open('/data/mapping', mappingGrants, (url) => {
    if (url.pathname === mappingApi + '/versions') return Response.json(
      [latest, 8, 7].filter((id, i, all) => all.indexOf(id) === i).map((id) => mappingVersion(id, 'direct')),
    );
    const id = Number(url.pathname.split('/').at(-1));
    if ([7, 8, 9, 10].includes(id)) return Response.json(mappingVersion(id, 'direct'));
    return mappingRequest(url);
  });
  const user = userEvent.setup();
  const openArchive = () => user.click(screen.getByRole('button', { name: '生效记录' }));
  const drawer = () => within(screen.getByRole('dialog', { name: '生效记录' }));
  await expectMappingPageOpened();
  expect(await screen.findByRole('checkbox', { name: '直接合同' })).toBeChecked();
  await screen.findByRole('button', { name: '生效记录' });
  await openArchive();
  expect(await drawer().findByText('来源: 合成生效版本 8')).toBeVisible();
  await user.click(drawer().getByRole('button', { name: '关闭生效记录' }));
  latest = 9;
  await openArchive();
  expect(await drawer().findByText('来源: 合成生效版本 9')).toBeVisible();
  const select = drawer().getByLabelText('选择生效记录');
  await user.selectOptions(select, '7');
  expect(await drawer().findByText('来源: 合成生效版本 7')).toBeVisible();
  latest = 10;
  await user.click(drawer().getByRole('button', { name: '刷新记录' }));
  expect(await drawer().findByText('来源: 合成生效版本 7')).toBeVisible();
  expect(drawer().getByLabelText('选择生效记录')).toHaveValue('7');
});

test('同版恢复地址变为无效对比参数时，拒绝迟到版本并保留当前草稿和地址', async () => {
  const replacement = '/data/mapping?history.restore=7&history.restorePeer=invalid&history.q=保留新地址';
  let request: RequestInit | undefined;
  let release!: (value: Response) => void;
  const delayed = new Promise<Response>((resolve) => { release = resolve; });
  let hold = false;
  open('/data/mapping?history.restore=7', mappingGrants, (url, options) => {
    if (url.pathname === mappingApi + '/versions/8') return Response.json(mappingVersion(8, 'direct'));
    if (url.pathname === mappingApi + '/versions/7') {
      if (!hold) return Response.json(mappingVersion(7, 'framework'));
      request = options;
      return delayed;
    }
    return mappingRequest(url);
  }, false, () => mappingGrants, true, replacement);
  const user = userEvent.setup();
  try {
    await expectMappingPageOpened();
    expect(await screen.findByRole('checkbox', { name: '直接合同' })).toBeChecked();
    await user.click(screen.getByRole('checkbox', { name: '框架合同' }));
    const initial = within(screen.getByRole('region', { name: '恢复历史映射' }));
    await user.click(await initial.findByRole('button', { name: /^恢复为草稿$/ }));
    const discard = await screen.findByRole('button', { name: /^舍弃$/ });
    hold = true;
    await user.click(discard);
    await waitFor(() => expect(request).toBeDefined());
    await user.click(screen.getByRole('link', { name: '替换恢复地址' }));
    expect(await screen.findByText('当前范围内没有指定的映射版本')).toBeVisible();
    const address = screen.getByLabelText('工作台测试地址');
    const latest = address.textContent;
    expect(latest).toContain('history.restorePeer=invalid');
    await act(async () => { release(Response.json(mappingVersion(7, 'framework'))); });
    expect(screen.getByRole('checkbox', { name: '直接合同' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
    expect(address.textContent).toBe(latest);
    expect(request?.signal?.aborted).toBe(true);
  } finally {
    release(notFound());
  }
});

test('UTC 浏览器跨午夜的列表和详情采用筛选及 CSV 的东八区业务日', async () => {
  const path = '/api/v1/system/audit-logs';
  const row = { id: 91, action: 'role.update', action_label: '编辑角色', user_id: 17, actor_name: '合成经办人',
    created_at: '2026-12-01T16:01:00Z', ip: null, request_id: null, resource_id: null, diff: null };
  const requests: URL[] = [];
  const original = Date.prototype.toLocaleString;
  const local = vi.spyOn(Date.prototype, 'toLocaleString').mockImplementation(function (this: Date, locales, options) {
    return original.call(this, locales, { timeZone: 'UTC', ...options });
  });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:synthetic-business-date'; }
    static revokeObjectURL() {}
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  open('/history?history.category=audit&history.from=2026-12-02&history.to=2026-12-02', ['system:audit:read'], (url) => {
    if (!url.pathname.startsWith(path)) return notFound();
    requests.push(url);
    if (url.pathname === path) return Response.json([row], { headers: { 'X-Total-Count': '1' } });
    if (url.pathname === path + '/91') return Response.json(row);
    return new Response('id\n91', { headers: { 'Content-Type': 'text/csv' } });
  });
  const user = userEvent.setup();
  const expected = '2026/12/2 00:01:00';
  try {
    await user.click(await screen.findByRole('button', { name: '查看审计 91' }));
    const drawer = await screen.findByRole('dialog', { name: '审计日志详情' });
    expect(await within(drawer).findByText(expected)).toBeVisible();
    await user.click(within(drawer).getByRole('button', { name: '关闭' }));
    expect(screen.getByText(expected)).toBeVisible();
    await user.click(screen.getByRole('button', { name: '导出 CSV' }));
    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    const filters = requests.filter(({ pathname }) => pathname === path || pathname === path + '/export');
    expect(filters).toHaveLength(2);
    for (const { searchParams } of filters) {
      expect(searchParams.get('start_at')).toBe('2026-12-02T00:00:00+08:00');
      expect(searchParams.get('end_at')).toBe('2026-12-02T23:59:59.999999+08:00');
    }
  } finally {
    local.mockRestore();
    click.mockRestore();
  }
});

test.each([true, false])('MCP 模块与总览的列表、详情和 CSV 各自沿用审计范围，模块=%s', async (module) => {
  const audit = '/api/v1/system/audit-logs';
  const common = { user_id: 17, actor_name: '合成经办人', created_at: day, ip: null, request_id: null, resource_id: null, diff: null };
  const mcp = { ...common, id: 51, action: 'mcp.tools.list.success', action_label: '企业工具目录调用' };
  const other = { ...common, id: 52, action: 'role.update', action_label: '编辑企业角色' };
  const actionRequests: string[] = [];
  const created = vi.fn<(csv: Blob) => string>().mockReturnValue('blob:synthetic-audit-range');
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = created;
    static revokeObjectURL() {}
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const scope = module ? 'enterprise_mcp_calls' : null;
  const start = module ? '/services/mcp?history.panel=1' : '/history?history.category=audit';
  open(start + '&history.q=合成', ['system:audit:read'], (url) => {
    const focused = url.searchParams.get('category') === 'enterprise_mcp_calls';
    if (url.pathname === audit) {
      const rows = focused ? [mcp] : [mcp, other];
      actionRequests.push('page:' + url.searchParams.get('category') + ':' + url.searchParams.get('q'));
      return Response.json(rows, { headers: { 'X-Total-Count': String(rows.length) } });
    }
    if (url.pathname === audit + '/51') {
      actionRequests.push('detail:' + url.searchParams.get('category'));
      return Response.json(mcp);
    }
    if (url.pathname === audit + '/export') {
      actionRequests.push('export:' + url.searchParams.get('category') + ':' + url.searchParams.get('q'));
      return new Response(focused ? 'id\n51' : 'id\n51\n52', { headers: { 'Content-Type': 'text/csv' } });
    }
    return notFound();
  });
  try {
    const user = userEvent.setup();
    expect(await screen.findByText('企业工具目录调用')).toBeVisible();
    if (module) expect(screen.queryByText('编辑企业角色')).not.toBeInTheDocument();
    else expect(screen.getByText('编辑企业角色')).toBeVisible();
    expect(document.querySelector('[data-history-results="audit"]')).toHaveAttribute('data-total', module ? '1' : '2');
    await user.click(screen.getByRole('button', { name: '查看审计 51' }));
    const drawer = await screen.findByRole('dialog', { name: '审计日志详情' });
    await user.click(within(drawer).getByRole('button', { name: '关闭' }));
    await user.click(screen.getByRole('button', { name: '导出 CSV' }));
    await waitFor(() => expect(created).toHaveBeenCalledTimes(1));
    expect(await created.mock.calls[0][0].text()).toBe(module ? 'id\n51' : 'id\n51\n52');
    expect(actionRequests).toEqual(expect.arrayContaining([
      'page:' + scope + ':合成', 'detail:' + scope, 'export:' + scope + ':合成',
    ]));
  } finally {
    click.mockRestore();
  }
});

test.each(['contract', 'report_share'] as const)('FDE 从 %s 发出的深链保持原空间与精确目标', async (kind) => {
  const contract = kind === 'contract';
  const number = '合同+%& 0007';
  const id = contract ? Buffer.from(number).toString('base64url') + '.' + '0'.repeat(64) : '81';
  const parent = contract ? null : 34;
  const params = new URLSearchParams({ workspace: '9', 'history.category': 'business', 'history.kind': kind,
    'history.record': kind, 'history.id': id });
  if (parent) params.set('history.parent', String(parent));
  open('/history?' + params, [], (url, options) => {
    if (url.pathname === '/api/v1/workspaces/9/history') return itemPage([]);
    if (url.pathname === '/api/v1/knowledge/contracts' && contract) {
      expect(url.searchParams.get('record_id')).toBe(id);
      expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('9');
      return Response.json([{ id, contract_no: number, customer_name: '合成用户公司' }]);
    }
    if (url.pathname === '/api/v1/analysis/reports/34/share-history' && !contract) {
      expect(url.searchParams.get('event_id')).toBe(id);
      return Response.json([{ id: 81, action: 'analytics.report.share', actor_id: 17, created_at: day }]);
    }
    return notFound();
  }, true);
  const link = await screen.findByRole('link', { name: '前往业务页面' });
  const target = new URL(link.getAttribute('href')!, 'http://localhost');
  expect(target.searchParams.get('workspace')).toBe('9');
  if (contract) {
    expect(target.pathname).toBe('/knowledge/contracts');
    expect(target.searchParams.get('contract_no')).toBe(number);
    expect(target.searchParams.get('record_id')).toBe(id);
  } else {
    expect(target.pathname).toBe('/analysis/reports');
    expect(target.searchParams.get('report_id')).toBe('34');
  }
});

test('MCP 历史直达同空间非调用审计时不展示旧详情', async () => {
  const attempts: Array<string | null> = [];
  open('/services/mcp?history.panel=1&history.record=audit&history.id=52', ['system:audit:read'], (url) => {
    if (url.pathname === '/api/v1/system/audit-logs') {
      return Response.json([], { headers: { 'X-Total-Count': '0' } });
    }
    if (url.pathname === '/api/v1/system/audit-logs/52') {
      const category = url.searchParams.get('category');
      attempts.push(category);
      return category === 'enterprise_mcp_calls' ? notFound()
        : Response.json({ id: 52, action_label: '其他模块的角色编辑详情' });
    }
    return notFound();
  });
  const panel = await screen.findByRole('dialog', { name: '审计日志详情' });
  expect(await within(panel).findByText('当前范围内没有这条记录')).toBeVisible();
  expect(screen.queryByText('其他模块的角色编辑详情')).not.toBeInTheDocument();
  expect(attempts).toEqual(['enterprise_mcp_calls']);
});
