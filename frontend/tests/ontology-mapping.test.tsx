import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

// 此处只给工作台提供登录状态与画布输入。校验、分配数量及历史版本
// 由 test_ontology_mapping_contract.py 调用真实后端和落仓数据验证。
function enterWorkbench() {
  sessionStorage.setItem('makb.session', 'mapping-fde-session');
  vi.stubGlobal('fetch', async (path: string, request?: RequestInit) => {
    if (path === '/api/v1/auth/me') return Response.json({
      workspace_id: 1, user_id: 17, username: 'fde_admin',
      is_fde_admin: true, permissions: [], role_ids: [], dept_id: null, dept_descendants: [],
    });
    if (path === '/api/v1/workspaces') return Response.json([
      { id: 1, code: 'factory-a', name: '精工制造' },
    ]);

    const requestHeaders = new Headers(request?.headers);
    expect(requestHeaders.get('X-Workspace-Id')).toBe('1');
    if (path === '/api/v1/ontology/mappings/templates') return Response.json({
      paths: [
        { code: 'direct', name: '直接合同' }, { code: 'framework', name: '框架合同' },
        { code: 'make_to_order', name: '按单生产' }, { code: 'merged', name: '合并生产' },
      ],
      objects: [
        { code: 'customers', name: '客户' },
        { code: 'contracts', name: '销售合同' },
        { code: 'opportunities', name: '商机' },
        { code: 'sales_orders', name: '销售订单' },
        { code: 'work_orders', name: '生产工单' },
        { code: 'production_allocations', name: '合产分配记录' },
        { code: 'shipments', name: '发货与签收' },
        { code: 'invoices', name: '开票' },
        { code: 'payments', name: '回款' },
      ],
    });
    if (path === '/api/v1/ontology/mappings/sources') return Response.json([
      { table_name: 'raw_erp_orders', columns: ['sales_order_no', 'customer_no'], excel_sources: [] },
      {
        table_name: 'raw_crm_contract_keys', columns: ['商机原编号', '手工合同号'],
        excel_sources: [{ batch_id: 7, filename: 'crm_contract_keys.xlsx', sheet_name: 'crm_contract_keys' }],
      },
    ]);
    if (path === '/api/v1/ontology/mappings/versions' && request?.method === 'GET') {
      return Response.json([]);
    }
    throw new Error(`用例未提供此请求的响应：${request?.method} ${path}`);
  });
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App /></MemoryRouter>);
  return userEvent.setup();
}

async function openMapping() {
  const user = enterWorkbench();
  const navigation = within(await screen.findByRole('navigation', { name: '工作台导航' }));
  await user.click(navigation.getByRole('link', { name: '对象与表映射' }));
  const main = within(screen.getByRole('main'));
  expect(await main.findByRole('heading', { name: '对象与表映射' })).toBeVisible();
  return main;
}

test('AC-01 对象与表映射显示合同、生产路径和工作空间数据来源', async () => {
  const main = await openMapping();
  for (const label of [
    '直接合同', '框架合同', '按单生产', /^(合并生产|合产)$/, '合产分配记录',
    'raw_erp_orders', /crm_contract_keys/,
  ]) {
    expect((await main.findAllByText(label))[0]).toBeVisible();
  }
});

test('AC-01 画布公开覆盖率、校验和 YAML 预览入口', async () => {
  const main = await openMapping();
  expect((await main.findAllByText(/覆盖率/))[0]).toBeVisible();
  expect((await main.findAllByText(/校验/))[0]).toBeVisible();
  expect(await main.findByRole('button', { name: /YAML\s*预览/i })).toBeVisible();
});

// 在固定候选 SHA 的真实浏览器复检节点拖线、主从与桥表样式、
// 校验状态随修改即时反馈、预览抽屉、底部状态条和保存后的历史回看。
