import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const service = '/services/mcp';
const auditList = '/api/v1/system/audit-logs';
const regularList = '/api/v1/workspaces/9/history';
const readiness = '/api/v1/services/mcp/readiness';
const mapping = '/api/v1/ontology/mappings';
const mappingGrants = ['ontology:mapping:read', 'ontology:mapping:activate'];
const mcpAuditGrants = ['system:audit:read'];
const draft = { enabled_paths: ['direct'], bindings: [], joins: [] };
const version = (id: number) => ({
  id, created_by: 17, created_at: '2026-12-01T00:00:00Z', yaml: '合成映射', draft,
});

function Address({ next }: { next?: string }) {
  const navigate = useNavigate();
  const location = useLocation();
  return <>
    <output aria-label="当前地址路径">{location.pathname}</output>
    <output aria-label="当前地址参数">{location.search}</output>
    {next && <>
      <button onClick={() => { void navigate(next); }}>打开测试地址</button>
      <button onClick={() => { void navigate(-1); }}>返回测试地址</button>
      <button onClick={() => { void navigate(1); }}>前进测试地址</button>
    </>}
  </>;
}

function open(start: string, permissions: string[], next?: string, response?: (url: URL, options?: RequestInit) => Promise<Response> | undefined) {
  const requests: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    const method = options?.method ?? 'GET';
    requests.push(method + ' ' + url.pathname + url.search);
    const pending = response?.(url, options);
    if (pending) return pending;
    if (url.pathname === '/api/v1/auth/me') return Response.json({
      user_id: 17, workspace_id: 9, username: '合成审阅人', is_fde_admin: false, data_scope: 'ALL', permissions,
    });
    if (url.pathname === '/api/v1/workspaces') return Response.json([{ id: 9, code: 'fixture', name: '合成工作空间' }]);
    if (url.pathname === readiness) return Response.json({ status: 'green', published: false, enabled: false,
      blockers: [], warnings: [], tools: [] });
    if (url.pathname === auditList) return Response.json([], { headers: { 'X-Total-Count': '0' } });
    if (url.pathname === regularList) return Response.json({ items: [], total: 0, offset: 0, limit: 20 });
    if (url.pathname === mapping + '/templates') return Response.json({ objects: [], paths: [
      { code: 'direct', name: '直接合同' }, { code: 'framework', name: '框架合同' },
    ] });
    if (url.pathname === mapping + '/sources') return Response.json([]);
    if (url.pathname === mapping + '/versions') return Response.json([version(9), version(8), version(7)]);
    if (/\/ontology\/mappings\/versions\/[789]$/.test(url.pathname)) {
      return Response.json(version(Number(url.pathname.split('/').at(-1))));
    }
    if (url.pathname === mapping + '/validate') return Response.json({
      valid: true, coverage: { mapped: 0, required: 0 }, issues: [], allocation_count: 0,
    });
    return Response.json({ detail: '合成资源未定义' }, { status: 404 });
  }));
  sessionStorage.setItem('makb.session', 'synthetic-history-address-scope');
  render(<MemoryRouter initialEntries={[start]}><App /><Address next={next} /></MemoryRouter>);
  return requests;
}

const hasInvalidMessage = () => screen.queryByText(/历史(?:页签|筛选)条件无效|历史页签参数无效/) !== null;
const isForbidden = () => screen.queryByText(/403.*无权|403.*无法进入|^403$/) !== null;
const requestsFor = (requests: string[], prefix: string) => requests.filter((line) => line.startsWith('GET ' + prefix));

test.each([
  ['/history?', 'invalid'],
  ['/history?', 'QQ.' + '0'.repeat(64) + '\n'],
  ['/history?', 'A.' + '0'.repeat(64)],
  ['/history?', '_w.' + '0'.repeat(64)],
  ['/history?', 'A'.repeat(641) + '.' + '0'.repeat(64)],
  ['/history?', 'QUFB'.repeat(41) + '.' + '0'.repeat(64)],
  ['/knowledge/contracts?history.panel=1&', 'invalid'],
])('非法合同历史地址拒绝挂载台账和详情 %#', async (path, id) => {
  const search = new URLSearchParams({ 'history.record': 'contract', 'history.id': id });
  const requests = open(path + search, mappingGrants);
  const attempts = () => [
    ...requestsFor(requests, regularList),
    ...requestsFor(requests, '/api/v1/knowledge/contracts'),
  ];
  await waitFor(() => expect(hasInvalidMessage() || attempts().length > 0).toBe(true));
  expect(attempts()).toEqual([]);
  expect(screen.getByText(/历史记录参数无效/)).toBeVisible();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

test.each(['history.sort=id%3Aasc', 'history.sort=created_at%3AASC',
  'history.sort=created_at%3Aasc&history.sort=created_at%3Adesc'])('非法历史排序地址拒绝挂载 %s', async (sort) => {
  const requests = open('/history?history.category=audit&' + sort, mcpAuditGrants);
  await waitFor(() => expect(hasInvalidMessage() || requestsFor(requests, auditList).length > 0).toBe(true));
  expect(requestsFor(requests, auditList)).toEqual([]);
  expect(screen.getByText(/历史排序参数无效|重复的历史参数/)).toBeVisible();
});

test.each([
  ['/history?history.category=batches', regularList, ['ingestion:read']],
  ['/history?history.category=audit', auditList, mcpAuditGrants],
  [service + '?history.panel=1', auditList, mcpAuditGrants],
])('历史时间排序由服务端执行并保留筛选，%s', async (path, endpoint, permissions) => {
  const requests = open(path + '&history.page=2&history.q=合成', permissions, undefined, (url) => {
    if (url.pathname !== endpoint) return;
    const limit = Number(url.searchParams.get('limit'));
    const offset = Number(url.searchParams.get('offset'));
    const start = url.searchParams.get('sort') === 'created_at:asc' ? 1 : 41;
    const id = start === 1 ? start + offset : start - offset;
    const row = { id, created_at: '2026-12-01T00:00:00Z' };
    return Promise.resolve(endpoint === auditList
      ? Response.json([{ ...row, action_label: '合成操作 ' + id }], { headers: { 'X-Total-Count': '41' } })
      : Response.json({ items: [{ ...row, kind: 'batch', title: '合成操作 ' + id, status: 'COMPLETED' }], total: 41, offset, limit }));
  });
  expect(await screen.findByText('合成操作 21')).toBeVisible();
  const time = screen.getByRole('columnheader', { name: '时间' });
  const user = userEvent.setup();
  await user.click(time);
  expect(await screen.findByText('合成操作 1')).toBeVisible();
  expect(time).toHaveAttribute('aria-sort', 'ascending');
  let address = new URLSearchParams(screen.getByLabelText('当前地址参数').textContent ?? '');
  expect(address.get('history.page')).toBeNull();
  expect(address.get('history.sort')).toBe('created_at:asc');
  await user.click(screen.getByTitle('2'));
  expect(await screen.findByText('合成操作 21')).toBeVisible();
  const latest = new URL(requestsFor(requests, endpoint).at(-1)!.slice(4), 'http://localhost');
  expect(latest.searchParams.get('sort')).toBe('created_at:asc');
  expect(latest.searchParams.get('offset')).toBe('20');
  expect(latest.searchParams.get('q')).toBe('合成');
  if (path.startsWith(service)) expect(latest.searchParams.get('category')).toBe('enterprise_mcp_calls');
  await user.click(time);
  await waitFor(() => expect(time).toHaveAttribute('aria-sort', 'descending'));
  await user.click(time);
  await waitFor(() => expect(time).not.toHaveAttribute('aria-sort'));
  address = new URLSearchParams(screen.getByLabelText('当前地址参数').textContent ?? '');
  expect(address.get('history.sort')).toBeNull();
});

test.each([
  ['', false], ['?history.panel=1', true],
])('合法的模块页签地址选择相应入口 %#', async (query, history) => {
  const requests = open(service + query, mcpAuditGrants);
  const tab = await screen.findByRole('tab', { name: history ? '历史记录' : '当前业务' });
  expect(tab).toHaveAttribute('aria-selected', 'true');
  await waitFor(() => expect(requestsFor(requests, auditList).length).toBeGreaterThan(0));
  const ledger = requestsFor(requests, auditList);
  expect(ledger.every((request) => request.includes('category=enterprise_mcp_calls'))).toBe(true);
  expect(ledger.map((request) => new URL(request.slice(4), 'http://localhost').searchParams.get('limit')))
    .toEqual(ledger.map(() => history ? '20' : '200'));
});

test.each([
  'history.panel=1&history.panel=1',
  'history.panel=0&history.panel=1',
  'history.panel=1&history.panel=0',
  'history.panel=01',
  'history.panel=',
])('非法模块页签显式拒绝且无替代读取 %s', async (query) => {
  const requests = open(service + '?' + query, mcpAuditGrants);
  await waitFor(() => expect(hasInvalidMessage() || requestsFor(requests, auditList).length > 0).toBe(true));
  const ledger = requestsFor(requests, auditList);
  expect(ledger).toEqual([]);
  expect(hasInvalidMessage()).toBe(true);
});

test('无历史审计权时合法模块历史页签仍优先 403', async () => {
  const requests = open(service + '?history.panel=1', ['mcp:publish']);
  expect(await screen.findByText(/403.*无法进入|^403$/)).toBeVisible();
  expect(requestsFor(requests, readiness)).toEqual([]);
  expect(requestsFor(requests, auditList)).toEqual([]);
});

test.each(['history.panel=0&history.panel=1', 'history.panel=1&history.panel=0'])(
  '无历史审计权时重复模块历史页签也优先 403 %s', async (query) => {
  const requests = open(service + '?' + query, ['mcp:publish']);
  await waitFor(() => expect(isForbidden() || requestsFor(requests, readiness).length > 0).toBe(true));
  const fallback = requestsFor(requests, readiness);
  expect(fallback).toEqual([]);
  expect(requestsFor(requests, auditList)).toEqual([]);
  expect(isForbidden()).toBe(true);
});

test('非法映射对比应阻断列表且重置清掉非法参数', async () => {
  const query = 'history.category=mappings&history.before=017&history.after=8&history.compare=1';
  const requests = open('/history?' + query, mappingGrants);
  await waitFor(() => expect(hasInvalidMessage() || requestsFor(requests, regularList).length > 0).toBe(true));
  const beforeReset = requestsFor(requests, regularList);
  const invalidMessage = hasInvalidMessage();
  await userEvent.setup().click(screen.getByRole('button', { name: '重置筛选' }));
  const resetAddress = screen.getByLabelText('当前地址参数').textContent ?? '';
  expect.soft(beforeReset).toEqual([]);
  expect.soft(invalidMessage).toBe(true);
  expect(resetAddress).not.toContain('history.before=017');
});

test.each([
  'history.restore=7&history.restore=7',
  'history.restore=7&history.restore=8',
  'history.restore=8&history.restore=7',
  'history.restore=7&history.restorePeer=8&history.restorePeer=8',
  'history.restore=7&history.restorePeer=8&history.restorePeer=017',
  'history.restore=7&history.restorePeer=017&history.restorePeer=8',
])('重复映射恢复参数必须拒绝且无历史版本读取 %s', async (query) => {
  const requests = open('/data/mapping?' + query, mappingGrants);
  await screen.findByRole('checkbox', { name: '直接合同' });
  const historical = requests.filter((request) => request === 'GET ' + mapping + '/versions/7'
    || request === 'GET ' + mapping + '/versions/8');
  const notice = screen.queryByText(/恢复.*(?:无效|重复)|当前范围内没有指定的映射版本/)?.textContent ?? null;
  const writes = requests.filter((request) => request === 'POST ' + mapping + '/versions');
  expect.soft(writes).toEqual([]);
  expect.soft(historical).toEqual([]);
  expect(notice).not.toBeNull();
});

test.each([
  [service, 'workspace=9&workspace=9&history.panel=1', mcpAuditGrants],
  ['/history', 'workspace=9&workspace=9&history.category=audit', mcpAuditGrants],
  ['/history', 'history.panel=1&history.panel=1&history.category=audit', mcpAuditGrants],
] as const)('重复工作空间或总览页签参数不回退到默认查询 %s %s', async (path, query, grants) => {
  const requests = open(path + '?' + query, [...grants]);
  expect(await screen.findByText(path === service ? '历史页签参数无效' : '历史筛选条件无效')).toBeVisible();
  expect(requestsFor(requests, auditList)).toEqual([]);
  expect(requestsFor(requests, readiness)).toEqual([]);
  expect(screen.queryByRole('button', { name: '导出 CSV' })).not.toBeInTheDocument();
});

test.each([
  'history.panel=0&history.panel=1&workspace=8',
  'history.panel=1&workspace=9&workspace=8',
  'history.panel=1&workspace=8&workspace=9',
])('模块历史地址含未授权空间优先 403 %s', async (query) => {
  const requests = open(service + '?' + query, mcpAuditGrants);
  expect(await screen.findByText(/403.*无法访问链接指定的企业工作空间/)).toBeVisible();
  expect(requestsFor(requests, readiness)).toEqual([]);
  expect(requestsFor(requests, auditList)).toEqual([]);
});

const compareCases = [
  ['mappings', 'history.before='],
  ['mappings', 'history.after=2147483648'],
  ['mappings', 'history.before=7&history.after=7'],
  ['mappings', 'history.before=7&history.after=8&history.compare=0'],
  ['mappings', 'history.before=7&history.after=8&history.compare='],
  ['mappings', 'history.before=7&history.compare=1'],
  ['mappings', 'history.before=7&history.before=7'],
  ['mappings', 'history.before=8&history.before=7'],
  ['mappings', 'history.before=7&history.before=8'],
  ['audit', 'history.before=7&history.after=8&history.compare=1'],
] as const;

test.each(compareCases)('非法对比不挂载历史列表、详情或导出 %s %s', async (category, query) => {
  const requests = open('/history?history.category=' + category + '&' + query, [...mappingGrants, ...mcpAuditGrants]);
  expect(await screen.findByText('历史筛选条件无效')).toBeVisible();
  expect(requestsFor(requests, regularList)).toEqual([]);
  expect(requestsFor(requests, auditList)).toEqual([]);
  expect(requestsFor(requests, mapping + '/versions/')).toEqual([]);
  expect(screen.queryByRole('button', { name: '导出 CSV' })).not.toBeInTheDocument();
});

test.each(['history.restorePeer=7', 'history.restore=', 'history.restore=017',
  'history.restore=2147483648', 'history.restore=7&history.restorePeer=7',
  'history.restore=7&history.restorePeer='])('非法恢复参数可一键清除并保留无关地址 %s', async (query) => {
  const requests = open('/data/mapping?keep=1&' + query, mappingGrants);
  expect(await screen.findByText(/恢复.*无效|当前范围内没有指定的映射版本/)).toBeVisible();
  expect(requestsFor(requests, mapping + '/versions/7')).toEqual([]);
  expect(requests.filter((request) => request.startsWith('POST ' + mapping + '/versions'))).toEqual([]);
  await userEvent.setup().click(screen.getByRole('button', { name: '取消恢复' }));
  expect(screen.getByLabelText('当前地址参数')).toHaveTextContent('?keep=1');
  expect(screen.queryByText(/恢复.*无效|当前范围内没有指定的映射版本/)).not.toBeInTheDocument();
});

test('已有映射草稿经历非法页签、前进后退及重置保持，非法地址不选任何页签', async () => {
  const invalid = '/data/mapping?keep=1&history.panel=0&history.panel=1';
  const invalidSearch = '?keep=1&history.panel=0&history.panel=1';
  const responseFor = () => Response.json({ objects: [], paths: [
    { code: 'direct', name: '直接合同' }, { code: 'framework', name: '框架合同' },
  ] });
  type ReturnStage = 'back' | 'reset';
  type HeldValidation = { signal: AbortSignal; response: Response; release: () => void };
  let stage: 'initial' | 'blocked' | ReturnStage = 'initial';
  const templateReads = { initial: 0, blocked: 0, back: 0, reset: 0 };
  const held: Partial<Record<ReturnStage, { response: Response; release: () => void }>> = {};
  const validatedDraft = { ...draft, enabled_paths: ['direct', 'framework'] };
  const completedValidations: Response[] = [];
  const heldValidations: HeldValidation[] = [];
  const requests = open('/data/mapping?keep=1', mappingGrants, invalid, (url, options) => {
    if (url.pathname === mapping + '/validate' && !url.search && options?.method === 'POST'
      && (stage === 'initial' || stage === 'back')
      && screen.queryByLabelText('当前地址路径')?.textContent === '/data/mapping'
      && screen.queryByLabelText('当前地址参数')?.textContent === '?keep=1') {
      const submitted = JSON.parse(String(options.body));
      if (JSON.stringify(submitted.enabled_paths) === JSON.stringify(validatedDraft.enabled_paths)) {
        expect(submitted).toEqual(validatedDraft);
        if (stage === 'initial') {
          const response = Response.json({
            valid: true, coverage: { mapped: 2, required: 2 }, issues: [], allocation_count: 0,
          });
          completedValidations.push(response);
          return Promise.resolve(response);
        }
        const { signal } = options;
        if (!signal) throw new Error('旧页校验未携带取消信号');
        const response = Response.json({
          valid: false, coverage: { mapped: 91, required: 97 }, issues: [], allocation_count: 0,
        });
        return new Promise<Response>((resolve) => {
          heldValidations.push({ signal, response, release: () => resolve(response) });
        });
      }
    }
    if (url.pathname !== mapping + '/templates') return;
    expect(options?.method ?? 'GET').toBe('GET');
    const count = ++templateReads[stage];
    const response = responseFor();
    if ((stage === 'back' || stage === 'reset') && count === 1) {
      const phase = stage;
      return new Promise<Response>((resolve) => {
        held[phase] = { response, release: () => resolve(response) };
      });
    }
    return Promise.resolve(response);
  });
  const user = userEvent.setup();
  const framework = await screen.findByRole('checkbox', { name: '框架合同' });
  expect(framework).not.toBeChecked();
  await user.click(framework);
  expect(framework).toBeChecked();

  async function checkRejected(navigation: '打开测试地址' | '前进测试地址', late?: HeldValidation) {
    const start = requests.length;
    stage = 'blocked';
    await user.click(screen.getByRole('button', { name: navigation }));
    expect(await screen.findByText('历史页签参数无效')).toBeVisible();
    expect(screen.getByLabelText('当前地址路径')).toHaveTextContent(/^\/data\/mapping$/);
    expect(screen.getByLabelText('当前地址参数').textContent).toBe(invalidSearch);
    expect(screen.queryByRole('tab', { name: '当前业务' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '映射配置' })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: '框架合同' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(requests.slice(start).filter((request) => request.includes(mapping) || request.includes(regularList)
      || request.includes(auditList))).toEqual([]);
    expect(templateReads.blocked).toBe(0);
    if (late) {
      expect(late.signal.aborted).toBe(true);
      await act(async () => { late.release(); });
      expect(late.response.bodyUsed).toBe(false);
      expect(screen.getByText('历史页签参数无效')).toBeVisible();
      expect(screen.getByLabelText('当前地址参数').textContent).toBe(invalidSearch);
      expect(screen.queryByRole('region', { name: '映射配置' })).not.toBeInTheDocument();
      expect(screen.queryByText('91 / 97')).not.toBeInTheDocument();
      expect(requests.slice(start).filter((request) => request.includes(mapping) || request.includes(regularList)
        || request.includes(auditList))).toEqual([]);
      expect(templateReads.blocked).toBe(0);
    }
  }

  async function checkReturn(phase: ReturnStage, button: '返回测试地址' | '重置历史页签') {
    stage = phase;
    await user.click(screen.getByRole('button', { name: button }));
    await waitFor(() => expect(templateReads[phase]).toBe(1));
    const read = held[phase];
    if (!read) throw new Error('对应的模板响应未进入受控阶段');
    const { response, release } = read;
    expect(screen.getByLabelText('当前地址路径')).toHaveTextContent(/^\/data\/mapping$/);
    expect(screen.getByLabelText('当前地址参数').textContent).toBe('?keep=1');
    expect(screen.queryByText('历史页签参数无效')).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '映射配置' })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: '框架合同' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(response.bodyUsed).toBe(false);
    console.info('DRAFT_RETURN', JSON.stringify({ stage: phase, count: templateReads[phase], bodyUsed: response.bodyUsed, submitted: false }));
    await act(async () => { release(); });
    expect(await screen.findByRole('checkbox', { name: '框架合同' })).toBeChecked();
    expect(response.bodyUsed).toBe(true);
    expect(templateReads[phase]).toBe(1);
    expect(screen.getByLabelText('当前地址参数').textContent).toBe('?keep=1');
    console.info('DRAFT_RETURN', JSON.stringify({ stage: phase, count: templateReads[phase], bodyUsed: response.bodyUsed, submitted: true }));
  }

  try {
    expect(await screen.findByText('2 / 2')).toBeVisible();
    expect(screen.getByText('校验通过')).toBeVisible();
    expect(completedValidations).toHaveLength(1);
    expect(completedValidations[0].bodyUsed).toBe(true);
    await checkRejected('打开测试地址');
    await checkReturn('back', '返回测试地址');
    await waitFor(() => expect(heldValidations).toHaveLength(1));
    const late = heldValidations[0];
    expect(late.signal.aborted).toBe(false);
    expect(late.response.bodyUsed).toBe(false);
    await checkRejected('前进测试地址', late);
    await checkReturn('reset', '重置历史页签');
    expect(screen.queryByText('91 / 97')).not.toBeInTheDocument();
    expect(heldValidations).toHaveLength(1);
    expect(templateReads).toEqual({ initial: 1, blocked: 0, back: 1, reset: 1 });
    expect(held.back?.response).not.toBe(held.reset?.response);
    expect(requests.filter((request) => request.startsWith('POST ' + mapping + '/versions'))).toEqual([]);
    console.info('DRAFT_RETURN_TOTALS', JSON.stringify(templateReads));
  } finally {
    heldValidations.forEach(({ release }) => release());
    held.back?.release();
    held.reset?.release();
  }
});

test('合法双版恢复读取在转入重复地址时取消并丢弃迟到结果', async () => {
  const requestInits: RequestInit[] = [];
  let resolveVersion!: (value: Response) => void;
  const delayed = new Promise<Response>((resolve) => { resolveVersion = resolve; });
  const requests = open('/data/mapping?history.restore=7&history.restorePeer=8', mappingGrants,
    '/data/mapping?history.restore=7&history.restorePeer=8&history.restorePeer=017',
    (url, options) => {
      if (url.pathname === mapping + '/versions/7' && options) {
        requestInits.push(options);
        return delayed;
      }
    });
  try {
    const user = userEvent.setup();
    await user.click(await screen.findByRole('checkbox', { name: '框架合同' }));
    expect(requestInits).toHaveLength(1);
    await user.click(screen.getByRole('button', { name: '打开测试地址' }));
    expect(await screen.findByText('当前范围内没有指定的映射版本')).toBeVisible();
    expect(requestInits[0].signal?.aborted).toBe(true);
    expect(requestInits).toHaveLength(1);
    await act(async () => { resolveVersion(Response.json(version(7))); });
    expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
    expect(screen.getByLabelText('当前地址参数')).toHaveTextContent('history.restorePeer=017');
    expect(screen.queryByRole('button', { name: '恢复为草稿' })).not.toBeInTheDocument();
    expect(requests.filter((request) => request.startsWith('POST ' + mapping + '/versions'))).toEqual([]);
  } finally {
    resolveVersion(Response.json(version(7)));
  }
});

test('合法切换历史页签保留草稿，离开映射工作台后返回重新读生效版本', async () => {
  const requests = open('/data/mapping?keep=1', mappingGrants, '/history?history.category=mappings');
  const user = userEvent.setup();
  await user.click(await screen.findByRole('checkbox', { name: '框架合同' }));
  expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
  await user.click(screen.getByRole('tab', { name: '历史记录' }));
  await waitFor(() => expect(requestsFor(requests, regularList).length).toBeGreaterThan(0));
  await user.click(screen.getByRole('tab', { name: '当前业务' }));
  expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
  const reads = requestsFor(requests, mapping + '/templates').length;
  await user.click(screen.getByRole('button', { name: '打开测试地址' }));
  expect(await screen.findByRole('heading', { name: '变更与追溯总览' })).toBeVisible();
  await user.click(screen.getByRole('button', { name: '返回测试地址' }));
  expect(await screen.findByRole('checkbox', { name: '框架合同' })).not.toBeChecked();
  expect(requestsFor(requests, mapping + '/templates').length).toBeGreaterThan(reads);
});

test('回到合法页签遇读取撤权时丢弃草稿，恢复访问也不回流', async () => {
  let denied = false;
  const requests = open('/data/mapping', mappingGrants, '/data/mapping?history.panel=0&history.panel=1',
    (url) => {
      if (denied && url.pathname === mapping + '/templates') {
        return Promise.resolve(Response.json({ detail: '当前空间映射访问已撤回' }, { status: 403 }));
      }
    });
  const user = userEvent.setup();
  await user.click(await screen.findByRole('checkbox', { name: '框架合同' }));
  expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
  await user.click(screen.getByRole('button', { name: '打开测试地址' }));
  expect(await screen.findByText('历史页签参数无效')).toBeVisible();
  denied = true;
  await user.click(screen.getByRole('button', { name: '返回测试地址' }));
  expect(await screen.findByText('当前空间映射访问已撤回')).toBeVisible();
  expect(screen.queryByRole('region', { name: '映射配置' })).not.toBeInTheDocument();
  denied = false;
  await user.click(screen.getByRole('button', { name: '重新加载' }));
  expect(await screen.findByRole('checkbox', { name: '框架合同' })).not.toBeChecked();
  expect(requests.filter((request) => request.startsWith('POST ' + mapping + '/versions'))).toEqual([]);
});

test('合成企业切换后返回原空间也不恢复旧编辑草稿', async () => {
  const scoped: string[] = [];
  const requests = open('/data/mapping?workspace=9', mappingGrants, '/data/mapping?workspace=10',
    (url, options) => {
      if (url.pathname === '/api/v1/auth/me') return Promise.resolve(Response.json({
        user_id: 17, workspace_id: 9, username: '合成审阅人', is_fde_admin: true, data_scope: 'ALL', permissions: mappingGrants,
      }));
      if (url.pathname === '/api/v1/workspaces') return Promise.resolve(Response.json([
        { id: 9, code: 'fixture', name: '合成工作空间' }, { id: 10, code: 'other', name: '第二合成工作空间' },
      ]));
      if (url.pathname === '/api/v1/ontology/objects/graph') return Promise.resolve(Response.json({ objects: [], capabilities: [] }));
      if (url.pathname === '/api/v1/ontology/objects') return Promise.resolve(Response.json([], { headers: { 'X-Total-Count': '0' } }));
      if (url.pathname === mapping + '/templates') scoped.push(new Headers(options?.headers).get('X-Workspace-Id') ?? '');
    });
  const user = userEvent.setup();
  const openMapping = async () => {
    const tab = await screen.findByRole('tab', { name: '落仓映射' });
    if (tab.getAttribute('aria-selected') !== 'true') await user.click(tab);
  };
  await openMapping();
  await user.click(await screen.findByRole('checkbox', { name: '框架合同' }));
  expect(screen.getByRole('checkbox', { name: '框架合同' })).toBeChecked();
  await user.click(screen.getByRole('button', { name: '打开测试地址' }));
  await openMapping();
  expect(await screen.findByRole('checkbox', { name: '框架合同' })).not.toBeChecked();
  await user.click(screen.getByRole('button', { name: '返回测试地址' }));
  await openMapping();
  expect(await screen.findByRole('checkbox', { name: '框架合同' })).not.toBeChecked();
  expect(scoped).toEqual(['9', '10', '9']);
  expect(requests.filter((request) => request.startsWith('POST ' + mapping + '/versions'))).toEqual([]);
});
