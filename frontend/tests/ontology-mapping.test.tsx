import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

// 此处只给工作台提供登录状态与画布输入。校验、分配数量及历史版本
// 由 test_ontology_mapping_contract.py 调用真实后端和落仓数据验证。
function enterWorkbench({ fde = true, address = '/analysis/overview' } = {}) {
  sessionStorage.setItem('makb.session', 'mapping-fde-session');
  const writes: unknown[] = [];
  vi.stubGlobal('fetch', async (path: string, request?: RequestInit) => {
    if (path === '/api/v1/auth/me') return Response.json({
      workspace_id: 1, user_id: 17, username: 'fde_admin',
      is_fde_admin: fde, permissions: fde ? [] : ['ontology:object:read', 'ontology:mapping:read', 'ontology:mapping:activate'],
      data_scope: 'ALL', role_ids: [], dept_id: null, dept_descendants: [],
    });
    if (path === '/api/v1/workspaces') return Response.json([
      { id: 1, code: 'factory-a', name: '精工制造' },
    ]);

    const requestHeaders = new Headers(request?.headers);
    expect(requestHeaders.get('X-Workspace-Id')).toBe('1');
    if (path === '/api/v1/ontology/objects/graph') return Response.json({ objects: [], capabilities: [] });
    if (path.startsWith('/api/v1/ontology/objects?')) return Response.json([], { headers: { 'X-Total-Count': '0' } });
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
    const version = { id: 7, created_by: 17, created_at: '2026-12-01T08:00:00+08:00',
      yaml: '合成映射', draft: { enabled_paths: ['direct'], bindings: [], joins: [] } };
    if (path === '/api/v1/ontology/mappings/versions/7') return Response.json(version);
    if (path === '/api/v1/ontology/mappings/validate') return Response.json({ valid: true, issues: [],
      coverage: { mapped: 0, required: 0 }, allocation_count: 0 });
    if (path === '/api/v1/ontology/mappings/versions' && request?.method === 'POST') {
      writes.push(JSON.parse(String(request.body)));
      return Response.json(version, { status: 201 });
    }
    throw new Error(`用例未提供此请求的响应：${request?.method} ${path}`);
  });
  render(<MemoryRouter initialEntries={[address]}><App /></MemoryRouter>);
  return { user: userEvent.setup(), writes };
}

async function openMapping() {
  const { user } = enterWorkbench();
  const navigation = within(await screen.findByRole('navigation', { name: '工作台导航' }));
  await user.click(navigation.getByRole('link', { name: '对象与表映射' }));
  const main = within(screen.getByRole('main'));
  await user.click(await main.findByRole('tab', { name: '落仓映射' }));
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

test('有映射发布权的企业成员可保存旧映射，不能配置开放本体', async () => {
  const { user, writes } = enterWorkbench({ fde: false, address: '/data/mapping' });
  await screen.findByRole('navigation', { name: '工作台导航' });
  const main = within(await screen.findByRole('main'));
  const mapping = await main.findByRole('tab', { name: '落仓映射' });
  expect(main.queryByRole('button', { name: '新建业务对象' })).toBeNull();
  await user.click(mapping);
  const path = await main.findByRole('checkbox', { name: '直接合同' });
  await user.click(path);
  const save = await main.findByRole('button', { name: '保存并生效' });
  await waitFor(() => expect(save).toBeEnabled());
  await user.click(save);
  await waitFor(() => expect(writes).toHaveLength(1));
});

test('FDE 从恢复地址直接定位落仓映射', async () => {
  enterWorkbench({ address: '/data/mapping?history.restore=7' });
  expect(await screen.findByRole('tab', { name: '落仓映射' })).toHaveAttribute('aria-selected', 'true');
  expect(await screen.findByRole('region', { name: '恢复历史映射' })).toBeVisible();
  expect(await screen.findByText('版本 7 将载入编辑草稿。')).toBeVisible();
});

test('AC-01 画布公开覆盖率、校验和 YAML 预览入口', async () => {
  const main = await openMapping();
  expect((await main.findAllByText(/覆盖率/))[0]).toBeVisible();
  expect((await main.findAllByText(/校验/))[0]).toBeVisible();
  expect(await main.findByRole('button', { name: /YAML\s*预览/i })).toBeVisible();
});

// 在固定候选 SHA 的真实浏览器复检节点拖线、主从与桥表样式、
// 校验状态随修改即时反馈、预览抽屉、底部状态条和保存后的历史回看。
