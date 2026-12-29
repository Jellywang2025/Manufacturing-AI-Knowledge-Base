import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const rulingsPath = '/api/v1/ontology/rulings';
const cardPath = `${rulingsPath}/21`;
const cardName = '客户交付数量';
const owner = { user_id: 17, username: '交付负责人林岚' };
const clerk = { user_id: 18, username: '销售经办陈敏' };
const ship = 'shipped_quantity';
const sign = 'signed_quantity';
const shipDefinition = '按发货算，合计实际出库件数';
const signDefinition = '按签收算，合计已核实的客户实收件数';
const confirmAction = /确认(口径|计算方法)|新增(口径)?版本|新建(口径)?版本/;
const first = {
  id: 31, version: 1, method: ship, definition: shipDefinition, effective_on: '2026-05-01',
  confirmed_by: owner.user_id, confirmed_by_name: owner.username, confirmed_at: '2026-05-02T08:25:00+08:00',
};
const second = {
  id: 32, version: 2, method: sign, definition: signDefinition, effective_on: '2026-05-16',
  confirmed_by: owner.user_id, confirmed_by_name: owner.username, confirmed_at: '2026-05-14T09:30:00+08:00',
};
const original = {
  id: 41, mode: 'published', method: ship, definition: shipDefinition, version_id: first.id,
  business_date: '2026-05-15', value: 130, unit: '件',
};
const recalculated = {
  ...original, id: 42, mode: 'recalculated', method: sign, definition: signDefinition,
  version_id: second.id, value: 65,
};

async function openCard({ viewer = clerk, hasRevision = false } = {}) {
  const versions = hasRevision ? [second, first] : [first];
  const snapshots = hasRevision ? [recalculated, original] : [original];
  const summary = { id: 21, name: cardName, metric_code: 'delivered_quantity', owner };
  sessionStorage.setItem('makb.session', 'ruling-test-session');
  vi.stubGlobal('fetch', async (path: string, request: RequestInit = {}) => {
    if (path === '/api/v1/auth/me') return Response.json({
      ...viewer, workspace_id: 1, is_fde_admin: false, data_scope: 'ALL',
      permissions: ['ontology:ruling:read', 'ontology:ruling:create', 'ontology:ruling:confirm'],
      role_ids: [4], dept_id: 3, dept_descendants: [],
    });
    if (path === '/api/v1/workspaces') return Response.json([
      { id: 1, code: 'factory-a', name: '交付口径工厂' },
    ]);
    if (path.startsWith('/api/v1/ontology/metrics?')) return Response.json([], { headers: { 'X-Total-Count': '0' } });
    if (path.startsWith('/api/v1/ontology/metrics/series-options?')) return Response.json([], { headers: { 'X-Total-Count': '0' } });
    if (path === '/api/v1/ontology/metrics/specs') return Response.json([]);
    if (new Headers(request.headers).get('X-Workspace-Id') !== '1') {
      return Response.json({ detail: '请选择正确的企业工作空间' }, { status: 403 });
    }
    if (path === rulingsPath) return Response.json([summary]);
    if (path === cardPath) return Response.json({
      ...summary,
      provenance: {
        mapping_version_id: 8, batch_id: 27, source_system: '工厂台账',
        filename: 'ruling_dispatch.xlsx', sheet_name: 'ruling_dispatch',
        created_at: '2026-05-14T08:00:00+08:00', raw_doc_nos: ['SH-101', 'SH-102', 'SH-103'],
      },
      comparison: [
        { method: ship, definition: shipDefinition, department_name: '销售部', value: 130, unit: '件' },
        { method: sign, definition: signDefinition, department_name: '仓库部', value: 65, unit: '件' },
      ],
    });
    if (path === `${cardPath}/versions` && request.method === 'POST') {
      if (viewer.user_id !== owner.user_id) {
        return Response.json({ detail: '仅指定的数据所有者可以确认' }, { status: 403 });
      }
      const input = JSON.parse(String(request.body));
      if (input.method !== sign || input.effective_on !== second.effective_on) {
        return Response.json({ detail: '请核对计算方法与生效日期' }, { status: 422 });
      }
      versions.unshift(second);
      return Response.json(second, { status: 201 });
    }
    if (path === `${cardPath}/versions`) return Response.json(versions);
    if (path === `${cardPath}/snapshots`) return Response.json(snapshots);
    if (path === `${cardPath}/audit-logs`) return Response.json(versions.length > 1 ? [{
      field: 'method', old_value: shipDefinition, new_value: signDefinition,
      confirmed_by: owner.user_id, confirmed_by_name: owner.username,
      confirmed_at: second.confirmed_at, effective_on: second.effective_on,
    }] : []);
    throw new Error(`裁决卡用例收到未预期的请求 ${request.method} ${path}`);
  });

  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App /></MemoryRouter>);
  const navigation = within(await screen.findByRole('navigation', { name: '工作台导航' }));
  await user.click(navigation.getByRole('link', { name: '指标口径裁决' }));
  const main = within(screen.getByRole('main'));
  await user.click(await main.findByRole('tab', { name: '既有交付裁决' }));
  expect(await main.findByRole('heading', { name: '指标口径裁决' })).toBeVisible();
  await user.click(await main.findByText(cardName, { exact: true }));
  return { user, main };
}

test('AC-02 经办人从工作台看到同批数字、部门主张与数据来源', async () => {
  const { main } = await openCard();
  const comparison = within(await main.findByRole('region', { name: /同批.*对照/ }));
  const shipping = await comparison.findByRole('row', { name: /销售部.*发货.*130\s*件/ });
  const signing = await comparison.findByRole('row', { name: /仓库部.*签收.*65\s*件/ });
  expect(shipping).toBeVisible();
  expect(signing).toBeVisible();
  expect(await main.findByText(/ruling_dispatch\.xlsx/)).toBeVisible();
  expect(await main.findByText(owner.username)).toBeVisible();
  const confirmation = main.queryByRole('button', { name: confirmAction });
  if (confirmation) expect(confirmation).toBeDisabled();
  expect(screen.getByRole('main')).not.toHaveTextContent(/delivered_quantity|shipped_quantity|signed_quantity/);
});

test('AC-02 数据所有者确认签收口径及生效日期后看到确认结果', async () => {
  const { user, main } = await openCard({ viewer: owner });
  await user.click(await main.findByRole('button', { name: confirmAction }));
  const dialog = screen.queryByRole('dialog', { name: confirmAction });
  const form = dialog ? within(dialog) : main;
  const method = form.queryByRole('combobox', { name: /计算方法/ });
  if (method) await user.selectOptions(method, form.getByRole('option', { name: /按签收算/ }));
  else await user.click(form.getByRole('radio', { name: /按签收算/ }));
  const date = form.getByLabelText(/生效日期/);
  await user.clear(date);
  await user.type(date, '2026-05-16');
  const editor = date.closest('form');
  await user.click((editor ? within(editor) : form).getByRole('button', {
    name: /^(确认|保存|确认口径|确认计算方法|保存口径)$/,
  }));

  const confirmed = await main.findByRole('region', { name: /已确认口径|口径版本/ });
  expect(confirmed).toHaveTextContent(/按签收算/);
  expect(confirmed).toHaveTextContent(/生效日期/);
  expect(confirmed).toHaveTextContent(/2026[-/]0?5[-/]16|2026年5月16日/);
  expect(confirmed).toHaveTextContent(owner.username);
});

test('AC-02 历史原发布数字与重算结果各自显示计算方法', async () => {
  const { user, main } = await openCard({ hasRevision: true });
  await user.click(await main.findByRole('button', { name: /历史结果|历史快照/ }));
  const published = await main.findByRole('region', { name: /原发布结果/ });
  const restated = await main.findByRole('region', { name: /重算结果/ });
  for (const result of [published, restated]) {
    expect(result).toHaveTextContent(/2026[-/]0?5[-/]15|2026年5月15日/);
  }
  expect(published).toHaveTextContent(/130\s*件/);
  expect(published).toHaveTextContent(/按发货算/);
  expect(restated).toHaveTextContent(/65\s*件/);
  expect(restated).toHaveTextContent(/按签收算/);
});

test('AC-09 数据日志逐项展示旧新方法、确认人、确认时间与另列生效日期', async () => {
  const { user, main } = await openCard({ hasRevision: true });
  await user.click(await main.findByRole('button', { name: '数据日志' }));
  const log = within(await main.findByRole('region', { name: '数据日志' }));
  for (const label of [/旧值|原方法/, /新值|新方法/, /确认人/, /确认时间/, /生效日期/]) {
    expect(await log.findByRole('columnheader', { name: label })).toBeVisible();
  }
  const change = await log.findByRole('row', { name: /发货.*签收/ });
  expect(change).toHaveTextContent(shipDefinition);
  expect(change).toHaveTextContent(signDefinition);
  expect(change).toHaveTextContent(owner.username);
  expect(change).toHaveTextContent(/2026[-/]0?5[-/]14|2026年5月14日/);
  expect(change).toHaveTextContent(/\b0[19]:30\b/);
  expect(change).toHaveTextContent(/2026[-/]0?5[-/]16|2026年5月16日/);
});
