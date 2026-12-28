import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const audit = '/history?history.category=audit';
const auditList = '/api/v1/system/audit-logs';
const records = '/api/v1/workspaces/9/history';

function HistoryNavigation() {
  const location = useLocation();
  const navigate = useNavigate();
  return <>
    <output aria-label="当前历史地址">{location.search}</output>
    <button onClick={() => navigate(audit)}>无编号地址</button>
    <button onClick={() => navigate(audit + '&history.actor=017')}>无效编号地址</button>
    <button onClick={() => navigate(-1)}>后退</button>
    <button onClick={() => navigate(1)}>前进</button>
  </>;
}

function openHistory(start: string, permissions = ['system:audit:read', 'ontology:mapping:read']) {
  const calls: URL[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost');
    calls.push(url);
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '核对员', is_fde_admin: false,
      data_scope: 'ALL', permissions,
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    const auditRow = { id: 82, action: 'role.update', action_label: '旧审计记录', actor_name: '合成操作人',
      user_id: 17, created_at: '2026-12-01T00:00:00Z', ip: null, request_id: null, resource_id: null, diff: null };
    if (url.pathname === auditList) return Response.json([auditRow], { headers: { 'X-Total-Count': '1' } });
    if (url.pathname === auditList + '/82') return Response.json(auditRow);
    if (url.pathname === records) return Response.json({ items: [], total: 0, limit: 20, offset: 0 });
    if (url.pathname === auditList + '/export') {
      return new Response('id,action\r\n', { headers: { 'Content-Type': 'text/csv' } });
    }
    return Response.json({ detail: '资源不存在' }, { status: 404 });
  }));
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:synthetic-csv'; }
    static revokeObjectURL() {}
  });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  sessionStorage.setItem('makb.session', 'synthetic-history-filter-session');
  render(<MemoryRouter initialEntries={[start]}><HistoryNavigation /><App /></MemoryRouter>);
  return {
    calls,
    latest: (path: string) => calls.filter((url) => url.pathname === path).at(-1)?.searchParams,
    user: userEvent.setup(),
  };
}

afterEach(() => vi.restoreAllMocks());

function actorAddress(value: string | undefined, base = audit) {
  return value === undefined ? base : base + '&' + new URLSearchParams({ 'history.actor': value });
}

async function expectBlocked(history: ReturnType<typeof openHistory>) {
  expect(await screen.findByText('历史筛选条件无效', { exact: true })).toBeVisible();
  expect(screen.queryByRole('button', { name: '导出 CSV' })).not.toBeInTheDocument();
  expect(history.calls.some((url) => url.pathname === records || url.pathname.startsWith(auditList))).toBe(false);
}

test.each([
  ['17', '17'], [undefined, ''], ['2147483647', '2147483647'],
])('审计深链编号 %s 的显示与列表、CSV 参数一致', async (input, expected) => {
  const history = openHistory(actorAddress(input));
  const control = await screen.findByLabelText('操作人编号');
  expect((control as HTMLInputElement).value).toBe(expected);
  await waitFor(() => expect(history.latest(auditList)?.get('user_id')).toBe(expected || null));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('user_id')).toBe(expected || null));
});

test.each(['017', '', '0', '-17', '2147483648', '1e2', '17x', ' 17 ', '+17'])(
  '非法深链编号 %j 显式拒绝且不发列表或导出', async (input) => {
    const history = openHistory(actorAddress(input));
    await expectBlocked(history);
    expect(screen.getByLabelText('操作人编号')).not.toHaveValue('17');
    await history.user.click(screen.getByRole('button', { name: '查询历史' }));
    await expectBlocked(history);
  },
);

test('等效筛选地址前进后退和重置均清除未提交的草稿', async () => {
  const history = openHistory(actorAddress('017'));
  const keyword = () => screen.getByLabelText('关键词');
  const actor = () => screen.getByLabelText('操作人编号') as HTMLInputElement;
  await expectBlocked(history);
  await history.user.type(keyword(), '未提交关键词');
  await history.user.click(screen.getByRole('button', { name: '无编号地址' }));
  expect(keyword()).toHaveValue('');
  expect(actor().value).toBe('');
  await history.user.type(keyword(), '返回前草稿');
  await history.user.click(screen.getByRole('button', { name: '后退' }));
  expect(screen.getByLabelText('当前历史地址')).toHaveTextContent('history.actor=017');
  expect(screen.getByText('历史筛选条件无效', { exact: true })).toBeVisible();
  expect(screen.queryByRole('button', { name: '导出 CSV' })).not.toBeInTheDocument();
  expect(actor().value).not.toBe('17');
  expect(keyword()).toHaveValue('');
  await history.user.type(keyword(), '前进前草稿');
  await history.user.click(screen.getByRole('button', { name: '前进' }));
  expect(keyword()).toHaveValue('');
  await history.user.type(actor(), '17');
  await history.user.type(keyword(), '重置前草稿');
  await history.user.click(screen.getByRole('button', { name: '重置筛选' }));
  expect(actor().value).toBe('');
  expect(keyword()).toHaveValue('');
  expect(screen.getByLabelText('当前历史地址')).not.toHaveTextContent('history.actor');
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('user_id')).toBeNull());
  expect(history.latest(auditList + '/export')?.has('q')).toBe(false);
});

test('手工输入非法编号保留已提交的审计范围', async () => {
  const history = openHistory(actorAddress('17'));
  const actor = await screen.findByLabelText('操作人编号');
  await history.user.clear(actor);
  await history.user.type(actor, '017');
  await history.user.click(screen.getByRole('button', { name: '查询历史' }));
  expect(await screen.findByText('请输入 1 至 2147483647 的规范整数编号')).toBeVisible();
  expect(screen.getByLabelText('当前历史地址')).toHaveTextContent('history.actor=17');
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('user_id')).toBe('17'));
  expect(history.latest(auditList)?.get('user_id')).toBe('17');
});

test('审计深链的文本长度、空白及业务日按实际查询显示和导出', async () => {
  const keyword = '关'.repeat(120);
  const action = 'a'.repeat(80);
  const address = new URLSearchParams({
    'history.q': ' ' + keyword + '尾 ', 'history.status': ' ' + action + 'tail ',
    'history.from': '2024-02-28', 'history.to': '2024-02-29',
  });
  const history = openHistory(audit + '&' + address);
  expect(await screen.findByLabelText('关键词')).toHaveValue(keyword);
  expect(screen.getByLabelText('动作代码')).toHaveValue(action);
  expect(screen.getByLabelText('开始日期')).toHaveValue('2024-02-28');
  expect(screen.getByLabelText('结束日期')).toHaveValue('2024-02-29');
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')).toBeDefined());
  for (const endpoint of [auditList, auditList + '/export']) {
    const query = history.latest(endpoint);
    expect(query?.get('q')).toBe(keyword);
    expect(query?.get('action')).toBe(action);
    expect(query?.get('start_at')).toBe('2024-02-28T00:00:00+08:00');
    expect(query?.get('end_at')).toBe('2024-02-29T23:59:59.999999+08:00');
  }
});

test('普通历史仍用 actor_id 并保留既有状态值', async () => {
  const history = openHistory('/history?history.category=business&history.kind=contract&history.actor=17&history.status=%20registered%20');
  expect((await screen.findByLabelText('来源批次落仓人编号') as HTMLInputElement).value).toBe('17');
  expect(await screen.findByText('已登记', { exact: true })).toBeVisible();
  await waitFor(() => expect(history.latest(records)?.get('actor_id')).toBe('17'));
  expect(history.latest(records)?.get('status')).toBe('registered');
  expect(history.latest(records)?.has('user_id')).toBe(false);
});

test('MCP 重置清除编号与草稿并保留列表和 CSV 的调用范围', async () => {
  const history = openHistory('/services/mcp?history.panel=1&history.actor=17&history.status=mcp.call.query_orders.allowed');
  expect((await screen.findByLabelText('操作人编号') as HTMLInputElement).value).toBe('17');
  await waitFor(() => expect(history.latest(auditList)?.get('user_id')).toBe('17'));
  await history.user.type(screen.getByLabelText('关键词'), '待重置');
  await history.user.click(screen.getByRole('button', { name: '重置筛选' }));
  expect((screen.getByLabelText('操作人编号') as HTMLInputElement).value).toBe('');
  expect(screen.getByLabelText('关键词')).toHaveValue('');
  expect(screen.getByLabelText('动作代码')).toHaveValue('');
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('category')).toBe('enterprise_mcp_calls'));
  for (const endpoint of [auditList, auditList + '/export']) {
    const query = history.latest(endpoint);
    expect(query?.get('category')).toBe('enterprise_mcp_calls');
    expect(query?.has('user_id')).toBe(false);
    expect(query?.has('action')).toBe(false);
  }
});


test('提交未编辑的截断文本时不放宽原动作代码匹配', async () => {
  const action = 'a'.repeat(79) + ' ';
  const raw = new URLSearchParams({ 'history.status': ' ' + action + 'tail ' });
  const history = openHistory(audit + '&' + raw);
  expect(await screen.findByLabelText('动作代码')).toHaveValue(action);
  await waitFor(() => expect(history.latest(auditList)?.get('action')).toBe(action));
  await history.user.click(screen.getByRole('button', { name: '查询历史' }));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('action')).toBe(action));
});

test.each([
  ['history.from=0000-01-01', '年零起点'],
  ['history.to=0000-01-01', '年零终点'],
  ['history.from=0001-01-01', '东八区起点转 UTC 下溢'],
  ['history.from=2026-02-29', '无效闰日'],
  ['history.to=10000-01-01', '超出最大年'],
  ['history.from=2026-12-03&history.to=2026-12-02', '倒序区间'],
  ['history.to=%20', '显式空白日期'],
])('日期条件 %s（%s）显式拒绝且不发请求', async (query) => {
  const history = openHistory(audit + '&' + query);
  await expectBlocked(history);
});

test.each([
  ['from', '0001-01-02', 'start_at', '0001-01-02T00:00:00+08:00'],
  ['to', '0001-01-01', 'end_at', '0001-01-01T23:59:59.999999+08:00'],
  ['to', '9999-12-31', 'end_at', '9999-12-31T23:59:59.999999+08:00'],
])('有效日期 %s=%s 使用相同列表和导出边界', async (field, day, parameter, expected) => {
  const history = openHistory(audit + '&' + new URLSearchParams({ ['history.' + field]: day }));
  expect(await screen.findByLabelText(field === 'from' ? '开始日期' : '结束日期')).toHaveValue(day);
  await waitFor(() => expect(history.latest(auditList)?.get(parameter)).toBe(expected));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get(parameter)).toBe(expected));
});

test.each([
  ['q', '甲\r乙'], ['q', '甲\n乙'], ['q', '甲\r\n乙'], ['q', '甲\n\n乙'], ['q', '甲\u2028乙'],
  ['status', 'role.\u2029update'], ['status', 'role.\u0000update'], ['status', 'role.\u0009update'],
  ['status', 'role.\u007fupdate'], ['q', '   '], ['status', ''], ['q', '甲'.repeat(120) + '\n乙'],
])('文本深链含无法忠实显示的 %s 参数时拒绝查询 %#', async (field, value) => {
  const history = openHistory(audit + '&' + new URLSearchParams({ ['history.' + field]: value }));
  await expectBlocked(history);
  await history.user.click(screen.getByRole('button', { name: '查询历史' }));
  await expectBlocked(history);
});

test.each([
  '/history?history.category=不存在',
  '/history?history.category=audit&history.kind=不存在',
  '/history?history.category=audit&history.kind=contract',
  audit + '&history.actor=17&history.actor=17',
  audit + '&history.actor=17&history.actor=18',
  audit + '&history.from=2026-12-02&history.from=2026-12-03',
  audit + '&history.page=0',
  audit + '&history.size=21',
  '/history?history.category=business&history.kind=contract&history.status=未知状态',
  '/history?history.category=business&history.kind=contract&history.q=甲%0A乙',
  '/services/mcp?history.panel=1&history.status=role.%0Dup',
])('非法或歧义筛选拒绝列表和 CSV %#', async (address) => {
  const history = openHistory(address);
  await expectBlocked(history);
});

test('纠正深链文本后以修正值查询和导出', async () => {
  const history = openHistory(audit + '&history.q=甲%0A乙');
  await expectBlocked(history);
  const keyword = screen.getByLabelText('关键词');
  await history.user.clear(keyword);
  await history.user.type(keyword, '甲乙✓');
  await history.user.click(screen.getByRole('button', { name: '查询历史' }));
  await waitFor(() => expect(history.latest(auditList)?.get('q')).toBe('甲乙✓'));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('q')).toBe('甲乙✓'));
});

test('重复编号在重置前不查询，重置后恢复明确的默认范围', async () => {
  const history = openHistory(audit + '&history.actor=17&history.actor=18');
  await expectBlocked(history);
  await history.user.click(screen.getByRole('button', { name: '重置筛选' }));
  await waitFor(() => expect(history.latest(auditList)?.has('user_id')).toBe(false));
  expect(screen.getByLabelText('当前历史地址')).not.toHaveTextContent('history.actor');
});

test('从有效审计详情前进至无效编号地址清除旧列表和详情', async () => {
  const history = openHistory(audit + '&history.record=audit&history.id=82');
  expect(await screen.findByRole('dialog', { name: '审计日志详情' })).toBeVisible();
  expect(await screen.findByRole('button', { name: '查看审计 82' })).toBeVisible();
  const before = history.calls.filter((url) => url.pathname.startsWith(auditList)).length;
  await history.user.click(screen.getByRole('button', { name: '无效编号地址' }));
  expect(await screen.findByText('历史筛选条件无效', { exact: true })).toBeVisible();
  expect(screen.queryByRole('dialog', { name: '审计日志详情' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '查看审计 82' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '导出 CSV' })).not.toBeInTheDocument();
  expect(history.calls.filter((url) => url.pathname.startsWith(auditList))).toHaveLength(before);
});

test('已知无权类别即使重复且筛选非法仍优先 403', async () => {
  const history = openHistory('/history?history.category=business&history.category=audit&history.actor=017', ['ontology:mapping:read']);
  expect(await screen.findByText('403', { exact: true })).toBeVisible();
  expect(screen.queryByText('历史筛选条件无效', { exact: true })).not.toBeInTheDocument();
  expect(history.calls.some((url) => url.pathname === records || url.pathname.startsWith(auditList))).toBe(false);
});

test('最大年份起点与截断 UTF 条件显示和请求一致', async () => {
  const prefix = '检'.repeat(119);
  const params = new URLSearchParams({ 'history.from': '9999-12-31', 'history.q': prefix + '😀尾' });
  const history = openHistory(audit + '&' + params);
  expect(await screen.findByLabelText('开始日期')).toHaveValue('9999-12-31');
  expect(screen.getByLabelText('关键词')).toHaveValue(prefix + '�');
  await waitFor(() => expect(history.latest(auditList)?.get('q')).toBe(prefix + '�'));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('q')).toBe(prefix + '�'));
  for (const endpoint of [auditList, auditList + '/export']) {
    expect(history.latest(endpoint)?.get('start_at')).toBe('9999-12-31T00:00:00+08:00');
  }
});

test('可在日期控件修正下溢条件后重新获得合法查询', async () => {
  const history = openHistory(audit + '&history.from=0001-01-01');
  await expectBlocked(history);
  const start = screen.getByLabelText('开始日期');
  await history.user.clear(start);
  await history.user.type(start, '0001-01-02');
  await history.user.click(screen.getByRole('button', { name: '查询历史' }));
  await waitFor(() => expect(history.latest(auditList)?.get('start_at')).toBe('0001-01-02T00:00:00+08:00'));
  expect(screen.queryByText('历史筛选条件无效', { exact: true })).not.toBeInTheDocument();
});
