import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';
import type { Batch } from '../src/features/ingestion/extract-and-load/api';

const batch = {
  batch_id: 17, source_system: 'ERP', status: 'completed', target_table: 'raw_orders', row_count: 2,
  filename: 'orders.csv', datasource_id: null, created_at: '2026-05-11T01:30:00Z',
  storage_key: 'raw-uploads/5/17/original.csv', sheet_name: null,
};
const failedBatch = { ...batch, batch_id: 19, status: 'failed', row_count: 0, datasource_id: 3 };

function openPage(permissions: string[] = [], admin = true, ledger?: Batch[], path = '/data/sources', failFirstPreview = false) {
  sessionStorage.setItem('makb.session', 'session-for-test');
  let failedSync = false;
  let previewAttempts = 0;
  const requests = vi.fn(async (url: string, options?: RequestInit) => {
    const { pathname, searchParams } = new URL(url, 'https://local.test');
    const path = pathname.replace('/api/v1', '');
    if (path === '/auth/me') return Response.json({
      username: '工厂成员', is_fde_admin: admin, workspace_id: admin ? null : 5, permissions,
    });
    if (path === '/workspaces') return Response.json([{ id: 5, name: '工厂 A' }]);
    if (path === '/ingestion/cde-list') {
      const finance = searchParams.get('role') === 'finance';
      return Response.json([{
        role: finance ? 'finance' : 'sales', table_code: 'orders', table_name: finance ? '开票台账' : '销售订单',
        required_fields: [{ field_code: 'order_no', field_name: '单号' }],
        sample_rows: [{ order_no: '001' }, { order_no: '002' }, { order_no: '003' }],
        masking_boundary: '用代号替换客户', plain_guide: '按实际单号填写',
      }]);
    }
    if (path === '/ingestion/uploads/preview') {
      if (++previewAttempts === 1 && failFirstPreview) {
        return Response.json({ detail: '暂时无法读取工作表' }, { status: 503 });
      }
      const file = (options?.body as FormData).get('file') as File;
      return Response.json({ sheets: file.name.endsWith('.xlsx') ? [
        { sheet_name: '订单', columns: ['order_no', 'customer'] },
        { sheet_name: '付款', columns: ['payment_no', 'amount'] },
      ] : [{ sheet_name: null, columns: ['order_no'] }] });
    }
    if (path === '/ingestion/uploads') return Response.json(batch);
    if (path === '/ingestion/batches') {
      const items = ledger ?? (failedSync ? [failedBatch, batch] : [batch]);
      const status = searchParams.get('status');
      const keyword = searchParams.get('q');
      const direction = searchParams.get('row_count_order');
      const filtered = items.filter((item) => (!status || item.status === status)
        && (!keyword || item.source_system.includes(keyword)));
      const ordered = filtered.sort((left, right) => {
        const difference = left.row_count - right.row_count;
        return (direction === 'asc' ? difference : direction === 'desc' ? -difference : 0) || right.batch_id - left.batch_id;
      });
      const offset = Number(searchParams.get('offset'));
      const size = Number(searchParams.get('limit')) || items.length;
      return Response.json(ordered.slice(offset, offset + size), { headers: { 'X-Total-Count': String(filtered.length) } });
    }
    if (path === '/ingestion/batches/17') return Response.json(batch);
    if (path === '/ingestion/batches/19' && failedSync) return Response.json(failedBatch);
    if (path.startsWith('/ingestion/batches/')) {
      const found = ledger?.find(({ batch_id }) => path.endsWith(`/${batch_id}`));
      return found ? Response.json(found) : new Response(null, { status: 404 });
    }
    if (path === '/ingestion/datasources' && options?.method === 'POST') return Response.json({ datasource_id: 3 });
    if (path === '/ingestion/datasources/test' && options?.method === 'POST') return Response.json({ reachable: true });
    if (path === '/ingestion/datasources/3' && options?.method === 'PUT') return Response.json({ datasource_id: 3 });
    if (path === '/ingestion/datasources' && !admin && permissions.length === 1
      && permissions[0] === 'ingestion:datasource:create') {
      return Response.json([{ datasource_id: 3, source_system: 'ERP', name: '订单库', db_type: 'postgresql' }]);
    }
    if (path === '/ingestion/datasources') return Response.json([
      { datasource_id: 3, source_system: 'ERP', name: '订单库', db_type: 'postgresql', password_masked: '****9876' },
      { datasource_id: 4, source_system: '仓储', name: '仓储库', db_type: 'sqlite', password_masked: '' },
    ]);
    if (path === '/ingestion/datasources/3/sync') {
      if (String(options?.body).includes('unrecorded_orders')) {
        return Response.json({ detail: '落仓未完成，请查看批次台账后重试' }, { status: 503 });
      }
      if (String(options?.body).includes('failed_orders')) {
        failedSync = true;
        return Response.json({ detail: '落仓未完成，请查看批次台账后重试' }, { status: 503 });
      }
      return Response.json({ ...batch, batch_id: 18 });
    }
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', requests);
  render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
  return { requests, user: userEvent.setup() };
}

test('单独的配置权可维护本空间脱敏数据源，不请求批次或同步', async () => {
  const { requests, user } = openPage(['ingestion:datasource:create'], false, undefined, '/data/sources?section=sources');
  await user.click(await screen.findByRole('button', { name: '编辑订单库' }));
  const editor = within(await screen.findByRole('dialog', { name: '编辑只读数据源' }));
  expect(editor.getByLabelText('数据源名称')).toHaveValue('订单库');
  expect(editor.getByLabelText('连接地址')).toHaveValue('');
  expect(screen.queryByLabelText('密码掩码')).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: '落仓批次记录' })).not.toBeInTheDocument();
  expect(requests.mock.calls.some(([url]) => /\/ingestion\/(?:batches|datasources\/\d+\/sync)/.test(url))).toBe(false);
});

test('脱敏编辑已有关系源须填写凭据，切换数据库类型也不能空密码保存', async () => {
  const { requests, user } = openPage(['ingestion:datasource:create'], false, undefined, '/data/sources?section=sources');
  await user.click(await screen.findByRole('button', { name: '编辑订单库' }));
  const editor = within(await screen.findByRole('dialog', { name: '编辑只读数据源' }));
  const editorSaves = () => requests.mock.calls.filter(([url, options]) =>
    url.endsWith('/ingestion/datasources/3') && options?.method === 'PUT');
  await user.type(editor.getByLabelText('连接地址'), 'postgresql://reader@synthetic.local/erp');
  await user.click(editor.getByRole('button', { name: '保存数据源' }));
  expect(editorSaves()).toHaveLength(0);
  const confirmation = within(await screen.findByRole('dialog', { name: '确认无密码保存' }));
  await user.click(confirmation.getByRole('button', { name: '取消' }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认无密码保存' })).not.toBeInTheDocument());
  await user.type(editor.getByLabelText('只读密码'), 'fixture-previous-type');
  await user.selectOptions(editor.getByLabelText('数据库类型'), 'mysql');
  expect(editor.getByLabelText('只读密码')).toHaveValue('');
  await user.type(editor.getByLabelText('连接地址'), 'mysql://reader@synthetic.local/erp');
  await user.click(editor.getByRole('button', { name: '保存数据源' }));
  expect(editorSaves()).toHaveLength(0);
  await user.type(editor.getByLabelText('只读密码'), 'fixture-new-type');
  await user.click(editor.getByRole('button', { name: '保存数据源' }));
  expect(await screen.findByText('已保存只读数据源')).toBeVisible();
  expect(editorSaves()).toHaveLength(1);
  expect(JSON.parse(String(editorSaves()[0][1]?.body))).toMatchObject({
    db_type: 'mysql', connection_uri: 'mysql://reader@synthetic.local/erp', password: 'fixture-new-type',
  });
});

test('仅有四字段的同类型关系源须明确二次确认才保存空密码', async () => {
  const { requests, user } = openPage(['ingestion:datasource:create'], false, undefined, '/data/sources?section=sources');
  const saves = () => requests.mock.calls.filter(([url, init]) => url.endsWith('/ingestion/datasources/3') && init?.method === 'PUT');
  await user.click(await screen.findByRole('button', { name: '编辑订单库' }));
  const editor = within(await screen.findByRole('dialog', { name: '编辑只读数据源' }));
  await user.clear(editor.getByLabelText('数据源名称'));
  await user.type(editor.getByLabelText('数据源名称'), '合成无密码订单库');
  await user.type(editor.getByLabelText('连接地址'), 'postgresql://reader@synthetic.local/erp');
  await user.click(editor.getByRole('button', { name: '测试连通' }));
  expect(await screen.findByText('只读连接测试通过')).toBeVisible();
  const probes = requests.mock.calls.filter(([url, init]) => url.endsWith('/ingestion/datasources/test') && init?.method === 'POST');
  expect(probes).toHaveLength(1);
  expect(JSON.parse(String(probes[0][1]?.body))).toMatchObject({ db_type: 'postgresql', password: '' });
  expect(saves()).toHaveLength(0);
  expect(screen.queryByRole('dialog', { name: '确认无密码保存' })).not.toBeInTheDocument();
  await user.click(editor.getByRole('button', { name: '保存数据源' }));
  const confirmation = await screen.findByRole('dialog', { name: '确认无密码保存' });
  expect(confirmation).toHaveTextContent(/清空或覆盖原有密码/);
  expect(saves()).toHaveLength(0);
  await user.click(within(confirmation).getByRole('button', { name: '取消' }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认无密码保存' })).not.toBeInTheDocument());
  expect(saves()).toHaveLength(0);
  await user.click(editor.getByRole('button', { name: '保存数据源' }));
  const confirmed = within(await screen.findByRole('dialog', { name: '确认无密码保存' }));
  await user.click(confirmed.getByRole('button', { name: '确认保存' }));
  expect(await screen.findByText('已保存只读数据源')).toBeVisible();
  expect(saves()).toHaveLength(1);
  expect(JSON.parse(String(saves()[0][1]?.body))).toEqual({
    name: '合成无密码订单库', source_system: 'ERP', db_type: 'postgresql',
    connection_uri: 'postgresql://reader@synthetic.local/erp', password: '',
  });
});

test('工作表嗅探临时失败可重读同一文件，并保留落仓输入', async () => {
  const { requests, user } = openPage([], true, undefined, '/data/sources?section=upload', true);
  const source = await screen.findByLabelText('来源系统');
  const target = screen.getByLabelText('目标原始表');
  await user.type(source, '合成 ERP');
  await user.type(target, 'raw_fixture');
  await user.upload(screen.getByLabelText('选择文件'), new File(['sheet'], 'fixture.xlsx'));
  expect(await screen.findByText('暂时无法读取工作表')).toBeVisible();
  expect(screen.getByRole('button', { name: '上传并落仓' })).toBeDisabled();
  await user.click(screen.getByRole('button', { name: '重新读取工作表' }));
  await user.selectOptions(await screen.findByLabelText('工作表名称'), '付款');
  await user.selectOptions(screen.getByLabelText('单号列'), 'payment_no');
  expect(source).toHaveValue('合成 ERP');
  expect(target).toHaveValue('raw_fixture');
  const submit = screen.getByRole('button', { name: '上传并落仓' });
  expect(submit).toBeEnabled();
  // 和已有上传用例一致，jsdom 的文件选择模拟不会更新原生 required 状态。
  fireEvent.submit(submit.closest('form')!);
  expect(await screen.findByText('批次 17 已落仓 2 行')).toBeVisible();
  const previews = requests.mock.calls.filter(([url]) => url.endsWith('/uploads/preview'));
  expect(previews).toHaveLength(2);
  expect(previews.map(([, request]) => ((request?.body as FormData).get('file') as File).name)).toEqual([
    'fixture.xlsx', 'fixture.xlsx',
  ]);
  const upload = requests.mock.calls.find(([url]) => url.endsWith('/uploads'))?.[1]?.body as FormData;
  expect(upload.get('target_table')).toBe('raw_fixture');
  expect(upload.get('sheet_name')).toBe('付款');
  expect(upload.get('doc_no_column')).toBe('payment_no');
});

test('从同路径批次通知清除排序，保留表实例并同步默认结果', async () => {
  const ledger = [
    { ...batch, batch_id: 17, row_count: 80 },
    { ...batch, batch_id: 18, row_count: 1, status: 'failed', datasource_id: 3 },
  ];
  const { requests } = openPage([], true, ledger, '/data/sources?section=sources&batches.order=desc');
  const region = await screen.findByRole('region', { name: '落仓批次记录' });
  const grid = within(region);
  await waitFor(() => expect(grid.getByRole('columnheader', { name: /^行数/ })).toHaveAttribute('aria-sort', 'descending'));
  fireEvent.click(screen.getByRole('button', { name: '通知消息中心' }));
  fireEvent.click(await screen.findByRole('link', { name: /同步失败 · 批次 18/ }));
  expect(await screen.findByRole('dialog', { name: '落仓批次 18' })).toBeVisible();
  await waitFor(() => {
    expect(requests.mock.calls.some(([url]) => url.endsWith('/ingestion/batches?limit=20&offset=0'))).toBe(true);
    expect(grid.getByRole('columnheader', { name: /^行数/ })).not.toHaveAttribute('aria-sort', 'descending');
    expect(grid.getAllByRole('button', { name: /^查看批次 / })[0]).toHaveAccessibleName('查看批次 18');
  });
  expect(screen.getByRole('region', { name: '落仓批次记录' })).toBe(region);
});

test('批次详情收拢实际表列并在关闭后恢复', async () => {
  openPage([], true, [batch], '/data/sources?section=sources');
  const grid = within(await screen.findByRole('region', { name: '落仓批次记录' }));
  const count = () => grid.getAllByRole('columnheader').length;
  const initial = count();
  expect(initial).toBeGreaterThan(5);
  fireEvent.click(await grid.findByRole('button', { name: '查看批次 17' }));
  const drawer = within(await screen.findByRole('dialog', { name: '落仓批次 17' }));
  expect(count()).toBeLessThanOrEqual(5);
  expect(grid.getByRole('button', { name: '查看批次 17' })).toBeVisible();
  expect(await drawer.findByText('创建时间', { exact: true })).toBeVisible();
  fireEvent.click(drawer.getByRole('button', { name: '关闭详情' }));
  expect(count()).toBe(initial);
});

test('批次远程表头排序重置页码，跨页与页签往返保留服务端结果', async () => {
  const ledger = Array.from({ length: 26 }, (_, index) => ({
    ...batch, batch_id: 101 + index, source_system: index === 25 ? '其他来源' : '合成 ERP',
    row_count: index % 2 ? 10 : 2,
  }));
  const { requests } = openPage([], true, ledger, '/data/sources?section=sources&batches.q=合成+ERP&batches.page=2');
  const grid = within(await screen.findByRole('region', { name: '落仓批次记录' }));
  const sorter = () => grid.getByRole('columnheader', { name: /^行数/ });
  const rows = () => grid.getAllByRole('button', { name: /^查看批次 / }).map((button) => Number(button.textContent));
  const lastRead = () => {
    const request = requests.mock.calls.filter(([url]) => url.includes('/ingestion/batches?limit=')).at(-1);
    return new URL(request?.[0] ?? '/', 'http://localhost').searchParams;
  };
  await waitFor(() => expect(rows()).toEqual([105, 104, 103, 102, 101]));
  fireEvent.click(sorter());
  await waitFor(() => {
    expect(lastRead().get('row_count_order')).toBe('asc');
    expect(lastRead().get('offset')).toBe('0');
    expect(lastRead().get('q')).toBe('合成 ERP');
    expect(lastRead().get('limit')).toBe('20');
    expect(rows().slice(0, 2)).toEqual([125, 123]);
  });
  fireEvent.click(sorter());
  await waitFor(() => {
    expect(lastRead().get('row_count_order')).toBe('desc');
    expect(rows().slice(0, 2)).toEqual([124, 122]);
  });
  fireEvent.click(grid.getByTitle('下一页'));
  await waitFor(() => {
    expect(lastRead().get('offset')).toBe('20');
    expect(rows()).toEqual([109, 107, 105, 103, 101]);
  });
  fireEvent.click(screen.getByRole('tab', { name: '组织与权限' }));
  expect(await screen.findByRole('heading', { name: '组织与权限', level: 1 })).toBeVisible();
  fireEvent.click(screen.getByRole('tab', { name: '数据源与落仓' }));
  const restored = within(await screen.findByRole('region', { name: '落仓批次记录' }));
  expect(restored.getByPlaceholderText('筛选列表')).toHaveValue('合成 ERP');
  await waitFor(() => {
    expect(restored.getByRole('columnheader', { name: /^行数/ })).toHaveAttribute('aria-sort', 'descending');
    expect(lastRead().get('offset')).toBe('20');
    expect(restored.getAllByRole('button', { name: /^查看批次 / }).map((button) => Number(button.textContent)))
      .toEqual([109, 107, 105, 103, 101]);
  });
  fireEvent.click(restored.getByRole('columnheader', { name: /^行数/ }));
  await waitFor(() => {
    expect(lastRead().has('row_count_order')).toBe(false);
    expect(lastRead().get('offset')).toBe('0');
    expect(restored.getByRole('button', { name: '查看批次 125' })).toBeVisible();
  });
});

test('按岗位切换取数清单并查看三行脱敏样例', async () => {
  const { user, requests } = openPage();
  expect(await screen.findByText('销售订单')).toBeVisible();
  await user.selectOptions(screen.getByLabelText('经办岗位'), 'finance');
  expect(await screen.findByText('开票台账')).toBeVisible();
  expect(screen.queryByText('销售订单')).not.toBeInTheDocument();
  await user.click(screen.getByText('查看 3 条样例'));
  expect(screen.getByText('003')).toBeVisible();
  expect(requests).toHaveBeenCalledWith('/api/v1/ingestion/cde-list?role=finance', expect.anything());
});

test('上传带空间头的 CSV，显示行数并从台账查看详情', async () => {
  const { user, requests } = openPage();
  await user.click(await screen.findByRole('button', { name: '文件上传' }));
  await user.type(screen.getByLabelText('来源系统'), 'ERP');
  await user.type(screen.getByLabelText('目标原始表'), 'raw_orders');
  const fileInput = screen.getByLabelText<HTMLInputElement>('选择文件');
  const file = new File(['order_no\n001'], 'orders.csv', { type: 'text/csv' });
  await user.upload(fileInput, file);
  expect(fileInput.files?.[0]).toBe(file);
  await user.selectOptions(await screen.findByLabelText('单号列'), 'order_no');
  // jsdom 的文件选择模拟不会更新原生 required 状态，实际表单点击另外用 Chrome 验证。
  fireEvent.submit(screen.getByRole('button', { name: '上传并落仓' }).closest('form')!);
  expect(await screen.findByText('批次 17 已落仓 2 行')).toBeVisible();
  const upload = requests.mock.calls.find(([path]) => path.endsWith('/uploads'))?.[1];
  expect(new Headers(upload?.headers).get('X-Workspace-Id')).toBe('5');
  expect((upload?.body as FormData).get('target_table')).toBe('raw_orders');
  expect((upload?.body as FormData).get('doc_no_column')).toBe('order_no');
  expect(((upload?.body as FormData).get('file') as File).name).toBe('orders.csv');

  await user.click(screen.getByRole('button', { name: '只读同步与批次' }));
  await user.click(await screen.findByRole('button', { name: '查看批次 17' }));
  const detail = await screen.findByRole('dialog');
  expect(await within(detail).findByText('raw-uploads/5/17/original.csv')).toBeVisible();
});

test('Excel 工作表切换时只显示该表的首行列并按原名提交', async () => {
  const { user, requests } = openPage();
  await user.click(await screen.findByRole('button', { name: '文件上传' }));
  const file = new File(['synthetic workbook bytes'], '两张表.xlsx');
  await user.upload(screen.getByLabelText('选择文件'), file);
  const sheet = await screen.findByLabelText('工作表名称');
  await user.selectOptions(sheet, '订单');
  const columns = screen.getByLabelText('单号列');
  await user.selectOptions(columns, 'order_no');
  await user.selectOptions(sheet, '付款');
  expect(within(columns).queryByRole('option', { name: 'order_no' })).not.toBeInTheDocument();
  expect(columns).toHaveValue('');
  await user.selectOptions(columns, 'payment_no');
  await user.type(screen.getByLabelText('来源系统'), '合成 ERP');
  await user.type(screen.getByLabelText('目标原始表'), 'raw_payments');
  fireEvent.submit(screen.getByRole('button', { name: '上传并落仓' }).closest('form')!);
  expect(await screen.findByText('批次 17 已落仓 2 行')).toBeVisible();
  const upload = requests.mock.calls.find(([path]) => path.endsWith('/uploads'))?.[1]?.body as FormData;
  expect(upload.get('sheet_name')).toBe('付款');
  expect(upload.get('doc_no_column')).toBe('payment_no');
  expect(requests).toHaveBeenCalledWith('/api/v1/ingestion/uploads/preview', expect.anything());
});

test('源库密码输入掩码，保存后清空，并执行所选源库的只读同步', async () => {
  const { user, requests } = openPage();
  await user.click(await screen.findByRole('button', { name: '只读同步与批次' }));
  expect(await screen.findByText('****9876')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '配置只读数据源' }));
  const configure = screen.getByRole('dialog', { name: '配置只读数据源' });
  const password = within(configure).getByLabelText('只读密码');
  expect(password).toHaveAttribute('type', 'password');
  fireEvent.change(within(configure).getByLabelText('数据源名称'), { target: { value: '订单库' } });
  fireEvent.change(within(configure).getByLabelText('来源系统'), { target: { value: 'ERP' } });
  fireEvent.change(within(configure).getByLabelText('连接地址'), { target: { value: 'postgresql://reader@db/erp' } });
  await user.selectOptions(within(configure).getByLabelText('数据库类型'), 'sqlite');
  expect(within(configure).getByLabelText('连接地址')).toHaveValue('');
  fireEvent.change(within(configure).getByLabelText('连接地址'), { target: { value: 'sqlite:////data/sources/5/source.sqlite3' } });
  await user.selectOptions(within(configure).getByLabelText('数据库类型'), 'postgresql');
  expect(within(configure).getByLabelText('连接地址')).toHaveValue('postgresql://reader@db/erp');
  expect(within(configure).getByLabelText('只读密码')).toHaveAttribute('type', 'password');
  const currentPassword = within(configure).getByLabelText('只读密码');
  fireEvent.change(currentPassword, { target: { value: 'test-password-9876' } });
  await user.click(within(configure).getByRole('button', { name: '保存数据源' }));
  expect(await screen.findByText('已保存只读数据源')).toBeVisible();
  expect(screen.queryByDisplayValue('test-password-9876')).not.toBeInTheDocument();

  const sync = screen.getByRole('region', { name: '执行只读同步' });
  await user.selectOptions(await within(sync).findByLabelText('只读数据源'), '3');
  const query = 'SELECT order_no FROM orders';
  fireEvent.change(within(sync).getByLabelText('只读查询'), { target: { value: query } });
  fireEvent.change(within(sync).getByLabelText('目标原始表'), { target: { value: 'raw_orders' } });
  await user.click(within(sync).getByRole('button', { name: '同步并落仓' }));
  expect(await within(sync).findByText('批次 18 已落仓 2 行')).toBeVisible();
  const syncRequest = requests.mock.calls.find(([path]) => path.endsWith('/datasources/3/sync'))?.[1];
  expect(JSON.parse(String(syncRequest?.body))).toEqual({ query, target_table: 'raw_orders' });
  await user.selectOptions(within(sync).getByLabelText('只读数据源'), '4');
  expect(within(sync).queryByText('批次 18 已落仓 2 行')).not.toBeInTheDocument();
});

test('飞书连通测试与编辑走已授权的正式接口', async () => {
  const { user, requests } = openPage();
  await user.click(await screen.findByRole('button', { name: '只读同步与批次' }));
  await user.click(await screen.findByRole('button', { name: '编辑订单库' }));
  const dialog = within(screen.getByRole('dialog', { name: '编辑只读数据源' }));
  await user.selectOptions(dialog.getByLabelText('数据库类型'), 'feishu_bitable');
  fireEvent.change(dialog.getByLabelText('连接地址'), { target: { value: 'feishu://syntheticApp/baseId/tableId' } });
  fireEvent.change(dialog.getByLabelText('应用密钥'), { target: { value: 'example-unit-test-secret' } });
  fireEvent.change(dialog.getByLabelText('修改时间列'), { target: { value: '修改时间' } });
  fireEvent.change(dialog.getByLabelText('来源指纹列'), { target: { value: '来源标记' } });
  fireEvent.change(dialog.getByLabelText('本系统来源指纹'), { target: { value: 'local-importer' } });
  await user.click(dialog.getByRole('button', { name: '测试连通' }));
  expect(await dialog.findByText('只读连接测试通过')).toBeVisible();
  await user.click(dialog.getByRole('button', { name: '保存数据源' }));
  expect(await screen.findByText('已保存只读数据源')).toBeVisible();
  const probe = requests.mock.calls.find(([path]) => path.endsWith('/datasources/test'))?.[1];
  const update = requests.mock.calls.find(([path]) => path.endsWith('/datasources/3'))?.[1];
  expect(probe?.method).toBe('POST');
  expect(update?.method).toBe('PUT');
  expect(probe?.body).toBe(update?.body);
  expect(JSON.parse(String(probe?.body))).toMatchObject({ db_type: 'feishu_bitable', connector_config: {
    modified_field: '修改时间', fingerprint_field: '来源标记', source_fingerprint: 'local-importer',
  } });
});

test('同步失败时刷新台账并显示已登记的失败批次', async () => {
  const { user } = openPage();
  await user.click(await screen.findByRole('button', { name: '只读同步与批次' }));
  const sync = screen.getByRole('region', { name: '执行只读同步' });
  await user.selectOptions(await within(sync).findByLabelText('只读数据源'), '3');
  fireEvent.change(within(sync).getByLabelText('只读查询'), { target: { value: 'SELECT order_no FROM failed_orders' } });
  fireEvent.change(within(sync).getByLabelText('目标原始表'), { target: { value: 'raw_orders' } });
  expect(await screen.findByRole('button', { name: '查看批次 17' })).toBeVisible();
  await user.click(within(sync).getByRole('button', { name: '同步并落仓' }));
  expect(await within(sync).findByRole('alert')).toHaveTextContent('落仓未完成');
  expect(await screen.findByRole('button', { name: '查看批次 19' })).toBeVisible();
  expect(screen.getByText('落仓失败')).toBeVisible();
});

test.each([
  { description: '已落账', source: 'failed_orders', canRead: true, expectNotice: true },
  { description: '未落账', source: 'unrecorded_orders', canRead: true, expectNotice: false },
  { description: '无读取权', source: 'failed_orders', canRead: false, expectNotice: false },
])('R6 503 后通知依据失败批次实际读取：$description', async ({ source, canRead, expectNotice }) => {
  const { user, requests } = openPage(canRead ? [] : ['ingestion:datasource:sync'], canRead);
  await user.click(await screen.findByRole('button', { name: '只读同步与批次' }));
  const sync = within(screen.getByRole('region', { name: '执行只读同步' }));
  await user.selectOptions(await sync.findByLabelText('只读数据源'), '3');
  const bell = screen.getByRole('button', { name: '通知消息中心' });
  const redDot = () => bell.closest('.ant-badge')?.querySelector('.ant-badge-dot');
  expect(redDot()).toBeNull();
  fireEvent.change(sync.getByLabelText('只读查询'), { target: { value: `SELECT order_no FROM ${source}` } });
  fireEvent.change(sync.getByLabelText('目标原始表'), { target: { value: 'raw_orders' } });
  await user.click(sync.getByRole('button', { name: '同步并落仓' }));
  expect(await sync.findByRole('alert')).toHaveTextContent('落仓未完成');
  expect(requests.mock.calls.filter(([url]) => url.endsWith('/datasources/3/sync'))).toHaveLength(1);
  if (expectNotice) {
    expect(await screen.findByRole('button', { name: '查看批次 19' })).toBeVisible();
    await waitFor(() => expect(redDot()).toBeVisible());
    await user.click(bell);
    await user.click(await screen.findByRole('link', { name: /ERP · 同步失败 · 批次 19/ }));
    expect(await screen.findByRole('dialog', { name: '落仓批次 19' })).toBeVisible();
  } else {
    if (canRead) expect(await screen.findByRole('button', { name: '查看批次 17' })).toBeVisible();
    else expect(requests.mock.calls.some(([url]) => new URL(url, 'https://local.test').pathname.endsWith('/batches'))).toBe(false);
    expect(redDot()).toBeNull();
    await user.click(bell);
    expect(await screen.findByText('没有待处理通知')).toBeVisible();
    expect(screen.queryByRole('link', { name: /同步失败/ })).not.toBeInTheDocument();
  }
});

test('企业角色仅呈现其获授权的落仓入口', async () => {
  const { requests } = openPage(['ingestion:read'], false);
  expect(await screen.findByText('销售订单')).toBeVisible();
  expect(screen.queryByRole('button', { name: '文件上传' })).not.toBeInTheDocument();
  expect(requests.mock.calls.some(([url]) => url.includes('/ingestion/uploads'))).toBe(false);
});
