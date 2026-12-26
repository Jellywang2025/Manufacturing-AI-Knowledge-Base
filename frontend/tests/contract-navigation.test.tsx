import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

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
    if (path === '/knowledge/spaces/3/documents') return Response.json([item]);
    if (path === '/knowledge/documents/41') return Response.json(item);
    if (path === '/knowledge/documents/41/contract-link') {
      if (method === 'PUT') {
        expect(JSON.parse(String(options?.body))).toEqual({ record_id: 'record-selected' });
        linked = true;
        return new Response(null, { status: 204 });
      }
      return Response.json({ status: linked ? 'LINKED' : 'NEEDS_REVIEW', record_id: linked ? 'record-selected' : null });
    }
    if (path === `/knowledge/contracts?contract_no=${contractNo}`) return Response.json([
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
    if (path === '/knowledge/spaces/3/documents') return Response.json([contractFile(41), contractFile(42)]);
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
    if (path === `/knowledge/contracts?contract_no=${number}`) {
      return Response.json(number === 'HT-01' ? [second] : [first, second]);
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
    if (path === '/knowledge/contracts?contract_no=HT-88') return Response.json([first, second]);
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
