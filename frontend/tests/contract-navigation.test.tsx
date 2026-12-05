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
