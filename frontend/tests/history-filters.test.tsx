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
    <button onClick={() => navigate(-1)}>后退</button>
    <button onClick={() => navigate(1)}>前进</button>
  </>;
}

function openHistory(start: string) {
  const calls: URL[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost');
    calls.push(url);
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '核对员', is_fde_admin: false,
      data_scope: 'ALL', permissions: ['system:audit:read', 'ontology:mapping:read'],
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'factory', name: '合成机械厂' }]);
    if (url.pathname === auditList) return Response.json([], { headers: { 'X-Total-Count': '0' } });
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

test.each([
  ['17', '17'], ['017', ''], [undefined, ''], ['0', ''], ['-17', ''], ['2147483647', '2147483647'],
  ['2147483648', ''], ['1e2', ''], ['17x', ''], [' 17 ', ''], ['+17', ''],
])('审计深链编号 %s 的显示与列表、CSV 参数一致', async (input, expected) => {
  const history = openHistory(actorAddress(input));
  const control = await screen.findByLabelText('操作人编号');
  expect((control as HTMLInputElement).value).toBe(expected);
  await waitFor(() => expect(history.latest(auditList)?.get('user_id')).toBe(expected || null));
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')?.get('user_id')).toBe(expected || null));
});

test('等效筛选地址前进后退和重置均清除未提交的草稿', async () => {
  const history = openHistory(actorAddress('017'));
  const keyword = () => screen.getByLabelText('关键词');
  const actor = () => screen.getByLabelText('操作人编号') as HTMLInputElement;
  await screen.findByLabelText('操作人编号');
  await history.user.type(keyword(), '未提交关键词');
  await history.user.click(screen.getByRole('button', { name: '无编号地址' }));
  expect(keyword()).toHaveValue('');
  expect(actor().value).toBe('');
  await history.user.type(keyword(), '返回前草稿');
  await history.user.click(screen.getByRole('button', { name: '后退' }));
  expect(screen.getByLabelText('当前历史地址')).toHaveTextContent('history.actor=017');
  expect(actor().value).toBe('');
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
    'history.from': '2026-02-29', 'history.to': '2024-02-29',
  });
  const history = openHistory(audit + '&' + address);
  expect(await screen.findByLabelText('关键词')).toHaveValue(keyword);
  expect(screen.getByLabelText('动作代码')).toHaveValue(action);
  expect(screen.getByLabelText('开始日期')).toHaveValue('');
  expect(screen.getByLabelText('结束日期')).toHaveValue('2024-02-29');
  await history.user.click(screen.getByRole('button', { name: '导出 CSV' }));
  await waitFor(() => expect(history.latest(auditList + '/export')).toBeDefined());
  for (const endpoint of [auditList, auditList + '/export']) {
    const query = history.latest(endpoint);
    expect(query?.get('q')).toBe(keyword);
    expect(query?.get('action')).toBe(action);
    expect(query?.has('start_at')).toBe(false);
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

test('原 ISO 年零日期显式显示并保持既有请求边界', async () => {
  const history = openHistory(audit + '&history.from=0000-01-01');
  expect(await screen.findByLabelText('开始日期')).toHaveValue('0000-01-01');
  await waitFor(() => expect(history.latest(auditList)?.get('start_at')).toBe('0000-01-01T00:00:00+08:00'));
});
