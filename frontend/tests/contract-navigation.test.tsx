import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import type { ContractRecord } from '../src/features/knowledge/contracts/api';

test('合同经办人核对到已生效台账，从业务记录重新鉴权查看原件', async () => {
  const contractNo = 'CH-306';
  const filename = '机架采购合同.pdf';
  const preview = '/api/v1/knowledge/documents/41/preview?page=1';
  let linked = false;
  let revoked = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const method = options?.method ?? 'GET';
    const path = String(input).replace(/^\/api\/v1/, '');
    if (path === '/auth/me') return Response.json({
      user_id: 14, workspace_id: 9, username: '采购经办人', is_fde_admin: false, data_scope: 'ALL',
      permissions: ['knowledge:read', 'knowledge:manage', 'ontology:mapping:read'],
    });
    if (path === '/workspaces') return Response.json([{ id: 9, code: 'factory', name: '金工厂' }]);
    const headers = new Headers(options?.headers);
    expect(headers.get('Authorization')).toBe('Bearer contract-session');
    expect(headers.get('X-Workspace-Id')).toBe('9');
    const item = { id: 41, filename, can_read: true, can_manage: true, can_download: false, space_id: 3 };
    if (path === '/knowledge/spaces') return Response.json([{ id: 3, name: '采购资料' }]);
    if (path.startsWith('/knowledge/spaces/3/documents?')) return Response.json([item], { headers: { 'X-Total-Count': '1' } });
    if (path === '/knowledge/documents/41') return Response.json(item);
    if (path === '/knowledge/documents/41/contract-link') {
      if (method === 'PUT') {
        expect(JSON.parse(String(options?.body))).toEqual({ record_id: 'record-selected' });
        linked = true;
        return new Response(null, { status: 204 });
      }
      return Response.json({ status: linked ? 'LINKED' : 'NEEDS_REVIEW', record_id: linked ? 'record-selected' : null });
    }
    if (path.startsWith('/knowledge/contracts?')) return contractList([
      { id: 'record-other', contract_no: contractNo, customer_name: '长江配件', source_batch_id: 11,
        source_record_no: '181', documents: [] },
      { id: 'record-duplicate', contract_no: contractNo, customer_name: '长江配件', source_batch_id: 11,
        source_record_no: '181', documents: [] },
      { id: 'record-selected', contract_no: contractNo, customer_name: '永安机械', source_batch_id: 26,
        source_record_no: '208', documents: linked && !revoked ? [{ id: 41, filename, preview_url: preview }] : [] },
    ]);
    if (String(input) === preview) {
      if (revoked) return Response.json({ detail: '资料不存在或无权访问' }, { status: 404 });
      return new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'Content-Type': 'image/png' } });
    }
    throw new Error(`未预期的请求 ${method} ${path}`);
  });

  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:contract-review'; }
    static revokeObjectURL() {}
  });
  sessionStorage.setItem('makb.session', 'contract-session');
  render(<MemoryRouter initialEntries={['/knowledge/library/41']}><App /></MemoryRouter>);
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: '合同关联' }));
  expect(await screen.findByText('待人工核对')).toBeVisible();
  await user.type(screen.getByLabelText('合同号'), contractNo);
  await user.click(screen.getByRole('button', { name: '查询合同' }));
  expect(await screen.findAllByRole('radio', { name: /长江配件/ })).toHaveLength(2);
  expect(screen.getAllByRole('radio', { name: /长江配件/ }).every((input) => (input as HTMLInputElement).disabled)).toBe(true);
  await user.click(await screen.findByRole('radio', { name: /永安机械/ }));
  await user.click(screen.getByRole('button', { name: '确认关联' }));
  expect(await screen.findByText('已关联合同台账')).toBeVisible();
  await user.click(within(screen.getByRole('navigation', { name: '工作台导航' })).getByRole('link', { name: '合同台账' }));
  await screen.findByRole('heading', { name: '合同台账', level: 1 });
  await user.type(screen.getByLabelText('合同号'), contractNo);
  await user.click(screen.getByRole('button', { name: '查询合同' }));
  await user.click(await screen.findByRole('button', { name: /查看原件.*机架采购合同/ }));
  expect(await screen.findByRole('img', { name: /机架采购合同/ })).toBeVisible();
  await user.click(screen.getByRole('button', { name: '关闭合同原件' }));
  revoked = true;
  await user.click(screen.getByRole('button', { name: /查看原件.*机架采购合同/ }));
  expect(await screen.findByText('资料不存在或无权访问')).toBeVisible();
  expect(screen.queryByText(filename)).not.toBeInTheDocument();
  expect(screen.queryByRole('img', { name: /机架采购合同/ })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(([input]) => String(input) === preview)).toHaveLength(2);
});

type ContractResponse = (path: string, options?: RequestInit) => Response;

function installContracts(handle: ContractResponse) {
  const fetch = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, '');
    if (path === '/auth/me') return Response.json({
      user_id: 14, workspace_id: 9, username: '采购经办人', is_fde_admin: false, data_scope: 'ALL',
      permissions: ['knowledge:read', 'knowledge:manage', 'ontology:mapping:read'],
    });
    if (path === '/workspaces') return Response.json([{ id: 9, code: 'factory', name: '金工厂' }]);
    expect(new Headers(options?.headers).get('X-Workspace-Id')).toBe('9');
    if (path === '/knowledge/spaces') return Response.json([{ id: 3, name: '合同原件' }]);
    if (path.startsWith('/knowledge/spaces/3/documents?')) return Response.json([contractFile(41), contractFile(42)], { headers: { 'X-Total-Count': '2' } });
    if (path === '/knowledge/documents/41') return Response.json(contractFile(41));
    if (path === '/knowledge/documents/42') return Response.json(contractFile(42));
    return handle(path, options);
  });
  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:restored-contract'; }
    static revokeObjectURL() {}
  });
  sessionStorage.setItem('makb.session', 'contract-session');
  return fetch;
}

function contractFile(id: number) {
  return {
    id, filename: id === 41 ? '关联原件.pdf' : '另一行的原件.pdf',
    can_read: true, can_manage: true, can_download: false, space_id: 3,
    preview_url: `/api/v1/knowledge/documents/${id}/preview?page=1`,
  };
}

function openApp(path: string) {
  return render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
}

async function searchContract(user: ReturnType<typeof userEvent.setup>, number: string) {
  await user.type(await screen.findByLabelText('合同号'), number);
  await user.click(screen.getByRole('button', { name: '查询合同' }));
}

function contractRow(id: string, number: string, batch: number, date: string | null, amount: string | null) {
  return { id, contract_no: number, customer_name: '设备客户甲', source_batch_id: batch,
    source_record_no: number, signed_date: date, contract_amount: amount, documents: [] };
}

function contractList(rows: ContractRecord[]) {
  return Response.json(rows, { headers: { 'X-Total-Count': String(rows.length) } });
}

test.each(['唯一原件', '多份原件', '缺关联', '同名但记录不匹配', '文件不可预览', '非来向快搜'])('业务直达 %s 仅在唯一授权时自动预览', async (scenario) => {
  const no = 'HT-0008 / 甲';
  const id = 'link.0008/alpha';
  const first = { id: 41, filename: '关联原件.pdf', preview_url: '/api/v1/knowledge/documents/41/preview?page=1' };
  const second = { id: 42, filename: '另一个授权原件.pdf', preview_url: '/api/v1/knowledge/documents/42/preview?page=1' };
  const record = { ...contractRow(scenario === '同名但记录不匹配' ? 'another' : id, no, 51, null, null), documents:
    scenario === '缺关联' ? [] : scenario === '多份原件' ? [first, second] :
      scenario === '文件不可预览' ? [{ ...first, preview_url: null }] : [first] };
  const fetch = installContracts((path) => {
    const url = new URL(path, 'http://localhost');
    if (url.pathname === '/knowledge/contracts') {
      return contractList([record]);
    }
    if (url.pathname === '/knowledge/documents/41/preview') return new Response(new Uint8Array([137, 80, 78, 71]), {
      headers: { 'Content-Type': 'image/png', 'X-Page-Count': '1' },
    });
    throw new Error(`未预期的请求 ${path}`);
  });
  const query = new URLSearchParams({ contract_no: no, record_id: id });
  if (scenario !== '非来向快搜') query.set('preview', '1');
  openApp(`/knowledge/contracts?${query}`);
  const user = userEvent.setup();
  if (scenario === '唯一原件') {
    expect(await screen.findByRole('img', { name: /关联原件.pdf/ })).toBeVisible();
    await user.click(screen.getByRole('button', { name: '关闭合同原件' }));
    expect(screen.queryByRole('img', { name: /关联原件.pdf/ })).not.toBeInTheDocument();
  } else if (scenario === '同名但记录不匹配') {
    expect(await screen.findByText('当前无法查看已关联的合同记录。')).toBeVisible();
  } else if (scenario === '缺关联') {
    expect(await screen.findByText('暂无可见关联原件。')).toBeVisible();
  } else {
    expect(await screen.findByText(first.filename)).toBeVisible();
    expect(screen.queryByRole('dialog', { name: '合同原件' })).not.toBeInTheDocument();
    expect(screen.queryByRole('img', { name: /关联原件.pdf|另一个授权原件.pdf/ })).not.toBeInTheDocument();
  }
  const lookupCall = fetch.mock.calls.find(([input]) => String(input).startsWith('/api/v1/knowledge/contracts?'));
  expect(lookupCall).toBeDefined();
  const request = new URL(String(lookupCall?.[0]), 'http://localhost');
  expect(request.searchParams.get('record_id')).toBe(id);
  expect(request.searchParams.get('contract_no')).toBe(no);
  expect(fetch.mock.calls.filter(([input]) => String(input).includes('/preview?page=1'))).toHaveLength(scenario === '唯一原件' ? 1 : 0);
});

test('业务直达的原件重新校验后被拒绝，不继续显示原件', async () => {
  const number = 'HT-0009';
  const record = { ...contractRow('record-9', number, 16, null, null), documents: [contractFile(41)] };
  let offered = true;
  const fetch = installContracts((path) => {
    const url = new URL(path, 'http://localhost');
    if (url.pathname === '/knowledge/contracts') return contractList([{ ...record, documents: offered ? record.documents : [] }]);
    if (url.pathname === '/knowledge/documents/41/preview') {
      offered = false;
      return Response.json({ detail: '资料不存在或无权访问' }, { status: 404 });
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  openApp(`/knowledge/contracts?contract_no=${number}&record_id=${record.id}&preview=1`);
  expect(await screen.findByText('资料不存在或无权访问')).toBeVisible();
  expect(screen.queryByRole('img', { name: /关联原件/ })).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog', { name: '合同原件' })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(([input]) => String(input).includes('/preview?page=1'))).toHaveLength(1);
});

test('合同直达指定其他工作空间时不以当前空间查询同号记录', async () => {
  const fetch = installContracts((path) => { throw new Error(`未预期的请求 ${path}`); });
  openApp('/knowledge/contracts?workspace=10&contract_no=HT-0009&record_id=record-9&preview=1');
  expect(await screen.findByText('403 · 无法访问链接指定的企业工作空间')).toBeVisible();
  expect(screen.queryByText('当前无法查看已关联的合同记录。')).not.toBeInTheDocument();
  expect(screen.queryByLabelText('合同号')).not.toBeInTheDocument();
  expect(fetch.mock.calls.some(([input]) => String(input).includes('/knowledge/contracts?'))).toBe(false);
  expect(fetch.mock.calls.some(([input]) => String(input).includes('/preview?page=1'))).toBe(false);
});

test('同号超过首屏时用合同号与记录编号直达第 21 条，普通历史入口不自动打开原件', async () => {
  const number = 'HT-0021 / 合同';
  const candidates = Array.from({ length: 21 }, (_, index) => ({
    ...contractRow(`history.${index + 1}/测试`, number, index + 1, null, String(index + 1)),
    documents: index === 20 ? [contractFile(41)] : [],
  }));
  const expected = candidates[20];
  const fetch = installContracts((path) => {
    const url = new URL(path, 'http://localhost');
    if (url.pathname !== '/knowledge/contracts') throw new Error(`未预期的请求 ${path}`);
    const requested = url.searchParams.get('record_id');
    if (requested !== null) return contractList(candidates.filter((record) => record.id === requested));
    expect(url.searchParams.get('contract_no')).toBe(number);
    expect(url.searchParams.get('limit')).toBe('20');
    expect(url.searchParams.get('offset')).toBe('0');
    return Response.json(candidates.slice(0, 20), { headers: { 'X-Total-Count': '21' } });
  });
  const query = new URLSearchParams({ contract_no: number });
  const initial = openApp(`/knowledge/contracts?${query}`);
  expect(await screen.findByText('合同金额 20')).toBeVisible();
  expect(screen.queryByText('合同金额 21')).not.toBeInTheDocument();
  initial.unmount();

  query.set('record_id', expected.id);
  const history = openApp(`/knowledge/contracts?${query}`);
  expect(await screen.findByText('合同金额 21')).toBeVisible();
  expect(screen.getByRole('button', { name: '查看原件 关联原件.pdf' })).toBeVisible();
  expect(screen.queryByRole('dialog', { name: '合同原件' })).not.toBeInTheDocument();
  const lookup = fetch.mock.calls.map(([input]) => new URL(String(input), 'http://localhost')).find((url) =>
    url.pathname === '/api/v1/knowledge/contracts' && url.searchParams.get('record_id') === expected.id);
  expect(lookup?.searchParams.get('contract_no')).toBe(number);
  history.unmount();

  query.delete('contract_no');
  openApp(`/knowledge/contracts?${query}`);
  expect(await screen.findByText('合同金额 21')).toBeVisible();
  expect(screen.queryByRole('dialog', { name: '合同原件' })).not.toBeInTheDocument();
  expect(fetch.mock.calls.some(([input]) => String(input).includes('/preview?'))).toBe(false);
});

test('同批同客户同单号以可见签订日期与精确金额区分并确认指定记录', async () => {
  const first = contractRow('same-first', 'HT-77', 10, '2026-05-02', '200');
  const second = contractRow('same-second', 'HT-77', 10, '2026-05-03', '300');
  let linked = false;
  installContracts((path, options) => {
    if (path === '/knowledge/documents/41/contract-link') {
      if (options?.method === 'PUT') {
        expect(JSON.parse(String(options.body))).toEqual({ record_id: second.id });
        linked = true;
      }
      return Response.json(linked ? { status: 'LINKED', record_id: second.id, contract_no: 'HT-77' }
        : { status: 'NEEDS_REVIEW', record_id: null });
    }
    if (path === '/knowledge/contracts?contract_no=HT-77') return Response.json([first, second]);
    throw new Error(`未预期的请求 ${path}`);
  });
  openApp('/knowledge/library/41');
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: '合同关联' }));
  await searchContract(user, 'HT-77');
  const candidates = await screen.findAllByRole('radio');
  expect(candidates).toHaveLength(2);
  candidates.forEach((candidate) => expect(candidate).toBeEnabled());
  expect(screen.getByRole('radio', { name: /签订日期 2026-05-02.*合同金额 200/ })).toBeEnabled();
  await user.click(screen.getByRole('radio', { name: /签订日期 2026-05-03.*合同金额 300/ }));
  await user.click(screen.getByRole('button', { name: '确认关联' }));
  expect(await screen.findByText('已关联合同台账')).toBeVisible();
});

test.each(['HT-01', 'HT-88'])('重新打开 %s 资料时，按服务端记录定位且刷新后可以重新鉴权查看原件', async (number) => {
  const first = { ...contractRow('other+record', number, 11, '2026-05-04', '0'), documents: [contractFile(42)] };
  const second = { ...contractRow('opaque.+/=record', number, 12, '2026-05-05', '9007199254740993.04'), documents: [contractFile(41)] };
  let linked = number === 'HT-01';
  const fetch = installContracts((path, options) => {
    if (path === '/knowledge/documents/41/contract-link') {
      if (options?.method === 'PUT') {
        expect(JSON.parse(String(options.body))).toEqual({ record_id: second.id });
        linked = true;
      }
      return Response.json(linked ? { status: 'LINKED', record_id: second.id, contract_no: number }
        : { status: 'NEEDS_REVIEW', record_id: null });
    }
    const url = new URL(path, 'http://localhost');
    if (url.pathname === '/knowledge/contracts' && url.searchParams.get('contract_no') === number) {
      if (url.searchParams.has('record_id')) {
        expect(url.searchParams.get('record_id')).toBe(second.id);
        return contractList([second]);
      }
      return contractList(number === 'HT-01' ? [second] : [first, second]);
    }
    if (path === '/knowledge/documents/41/preview?page=1') {
      return new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'Content-Type': 'image/png' } });
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  const user = userEvent.setup();
  if (number === 'HT-88') {
    const beforeReopen = openApp('/knowledge/library/41');
    await user.click(await screen.findByRole('button', { name: '合同关联' }));
    await searchContract(user, number);
    const choices = await screen.findAllByRole('radio');
    expect(screen.getByText('合同金额 0')).toBeVisible();
    await user.click(choices[1]);
    await user.click(screen.getByRole('button', { name: '确认关联' }));
    expect(await screen.findByText('已关联合同台账')).toBeVisible();
    beforeReopen.unmount();
  }
  const reopened = openApp('/knowledge/library/41');
  await user.click(await screen.findByRole('button', { name: '合同关联' }));
  const link = await screen.findByRole('link', { name: '打开合同台账' });
  const href = link.getAttribute('href') ?? '';
  expect(new URLSearchParams(href.split('?')[1]).get('record_id')).toBe(second.id);
  await user.click(link);
  expect(await screen.findByText('合同金额 9007199254740993.04')).toBeVisible();
  expect(screen.queryByText('另一行的原件.pdf')).not.toBeInTheDocument();
  reopened.unmount();

  openApp(href);
  await user.click(await screen.findByRole('button', { name: '查看原件 关联原件.pdf' }));
  expect(await screen.findByRole('img', { name: /关联原件/ })).toBeVisible();
  expect(fetch.mock.calls.filter(([input]) => String(input) === contractFile(41).preview_url)).toHaveLength(1);
});

test('已关联合同记录不在当次台账回执时避免误跳，显式查询才展示同号全部记录', async () => {
  const first = { ...contractRow('another-mapped-row', 'HT-88', 11, null, '0'), documents: [contractFile(42)] };
  const second = contractRow('new-active-row', 'HT-88', 12, null, null);
  installContracts((path) => {
    const url = new URL(path, 'http://localhost');
    if (url.pathname === '/knowledge/contracts' && url.searchParams.get('contract_no') === 'HT-88') {
      return contractList(url.searchParams.has('record_id') ? [] : [first, second]);
    }
    throw new Error(`未预期的请求 ${path}`);
  });
  openApp('/knowledge/contracts?contract_no=HT-88&record_id=previous-mapped-row');
  const user = userEvent.setup();
  expect(await screen.findByText('当前无法查看已关联的合同记录。')).toBeVisible();
  expect(screen.queryByText('另一行的原件.pdf')).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '查询合同' }));
  expect(await screen.findByRole('button', { name: '查看原件 另一行的原件.pdf' })).toBeVisible();
  expect(screen.getByText('合同金额 0')).toBeVisible();
  expect(screen.queryByText('当前无法查看已关联的合同记录。')).not.toBeInTheDocument();
});
