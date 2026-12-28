import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../src/app/App';
import type { DataGap, QualityRun, Reconciliation } from '../src/features/ingestion/quality-and-gap/api';

const prefix = '/api/v1/ingestion';
const dimensions = [
  ['completeness', '完整性'], ['consistency', '一致性'], ['timeliness', '及时性'],
  ['accuracy', '准确性'], ['uniqueness', '唯一性'], ['alignment', '关联对齐率'],
];
const issue = {
  id: 1, dimension: 'completeness', table_name: 'raw_shipments', raw_doc_no: '0002',
  field_name: 'customer_signed_at', issue_type: 'missing_receipt_date', plain_summary: '发货单缺少客户签收日期。',
};
const question: Reconciliation = {
  id: 1, run_id: 1, table_name: issue.table_name, raw_doc_no: issue.raw_doc_no, issue_type: issue.issue_type,
  question: '发货单缺少签收日期，这张单据属于哪种情况？',
  options: ['已收到回单，日期未录入', '客户尚未签收'],
  status: 'PENDING', selected_option: null, business_note: null,
};
const receiptGap: DataGap = {
  id: 1, title: '签收日期待补', affected_scope: '本月发货', degradation_strategy: '标记缺少回单的单据',
  owner_name: '仓库经办人', gap_type: 'missing_receipt_date', status: 'OPEN',
  supplement_row_count: 0, supplement_table: null,
};

const repairRoot = '/data/quality?section=gaps&gapStatus=open&workspace=1';
const receiptRepair = `${repairRoot}&repairCode=missing_receipt_date`;
const gapDetail = { ...receiptGap, id: 251, workspace_id: 1, title: '深页签收缺口' };
const receiptFacts = [
  { ref: 'a'.repeat(64), sales_order_no: '订单甲', shipment_no: '同号出库' },
  { ref: 'b'.repeat(64), sales_order_no: '订单乙', shipment_no: '同号出库' },
];
const allocationFact = { ref: 'c'.repeat(64), work_order_no: '待分配工单' };
const readinessPath = '/api/v1/services/mcp/readiness';
const gapsPath = `${prefix}/data-gaps`;
const isGapPageRead = (url: string) => url === gapsPath || url.startsWith(`${gapsPath}/`);
function repairs(gapIds = [251], facts = receiptFacts) {
  return { repair_targets: [
    { code: 'missing_receipt_date', gap_ids: gapIds, facts },
    { code: 'missing_production_allocation', gap_ids: [], facts: [allocationFact] },
  ] };
}

function openRepair(path: string, {
  permissions = ['mcp:publish', 'ingestion:gap:read'], readiness = () => Response.json(repairs()),
  readGap = () => Response.json(gapDetail), writeGap, uploadGap, downloadTemplate,
}: {
  permissions?: string[]; readiness?: () => Response | Promise<Response>; readGap?: () => Response | Promise<Response>;
  writeGap?: (method: string, body: string) => Promise<Response>;
  uploadGap?: (form: FormData) => Promise<Response>;
  downloadTemplate?: (signal?: AbortSignal | null) => Promise<Response>;
} = {}) {
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url === '/api/v1/auth/me') return Response.json({
      username: '合成核对员', workspace_id: 1, user_id: 2, is_fde_admin: false, permissions,
    });
    if (url === '/api/v1/workspaces') return Response.json([{ id: 1, name: '一厂', code: 'factory-a' }]);
    if (url === readinessPath) return readiness();
    if (url === `${gapsPath}/251/supplements?require_unresolved=true` && options?.method === 'POST' && options.body instanceof FormData) {
      return uploadGap?.(options.body) ?? new Response(null, { status: 405 });
    }
    if (url === `${gapsPath}/251/template?format=xlsx`) {
      return downloadTemplate?.(options?.signal) ?? new Response(null, { status: 405 });
    }
    if (url === `${gapsPath}/251?require_unresolved=true` && (options?.method === 'PATCH' || options?.method === 'DELETE')) {
      return writeGap?.(options.method, String(options.body)) ?? new Response(null, { status: 405 });
    }
    if (url === `${gapsPath}/251` && options?.method === 'GET') return readGap();
    if (url === `${prefix}/data-gaps` && options?.method === 'GET') return Response.json([receiptGap]);
    if (url === `${gapsPath}?status=OPEN&limit=1` || url === `${gapsPath}?status=IN_PROGRESS&limit=1`) {
      return Response.json([], { headers: { 'X-Total-Count': '0' } });
    }
    if (url === `${prefix}/quality/checks/latest`) return Response.json(null);
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'repair-fixture');
  const router = createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: [path] });
  render(<RouterProvider router={router} />);
  return { fetch, router, user: userEvent.setup(), writes: () => fetch.mock.calls.filter(([, init]) => init?.method !== 'GET') };
}

describe('MCP 黄灯目标', () => {
  const conflicts = [404, 409].flatMap((status) => ['编辑', '补录', '删除'].map((operation) => ({ operation, status })));
  it.each(conflicts)('另一人已删除或结案时，精确$operation 收到 $status 后撤下旧表单并重新核验', async ({ operation, status }) => {
    let resolved = false;
    const conflict = async () => {
      resolved = true;
      return Response.json({ detail: status === 404 ? '数据缺口不存在' : '数据缺口已结案，请重新核验' }, { status });
    };
    const readiness = vi.fn(() => Response.json(repairs(resolved ? [] : [251])));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write', 'ingestion:gap:upload'],
      readiness, writeGap: conflict, uploadGap: conflict,
    });
    const upload = operation === '补录';
    const edit = operation === '编辑';
    await user.click(await screen.findByRole('button', { name: edit ? '编辑及流转' : upload ? '上传补录' : '删除' }));
    const dialog = within(await screen.findByRole('dialog'));
    if (edit) {
      await user.clear(dialog.getByLabelText('责任人'));
      await user.type(dialog.getByLabelText('责任人'), '接班人');
    } else if (upload) {
      await user.upload(dialog.getByLabelText('补录文件'), new File(['1'], '回单.csv', { type: 'text/csv' }));
    }
    await user.click(dialog.getByRole('button', { name: edit ? '保存缺口' : upload ? '上传并落仓' : '确认删除' }));
    expect(writes()).toHaveLength(1);
    const [url, init] = writes()[0];
    if (edit) expect(JSON.parse(String(init?.body))).toEqual({ owner_name: '接班人' });
    expect(url).toBe(`${gapsPath}/251${upload ? '/supplements' : ''}?require_unresolved=true`);
    expect(await screen.findByText('无法查看指定的数据缺口修复目标。')).toBeVisible();
    expect(readiness).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByText('数据缺口已结案')).not.toBeInTheDocument();
    expect(screen.queryByText('数据缺口已删除')).not.toBeInTheDocument();
  });

  it('登记与事实共存时，精确读取深页缺口，不读首页替代，也不写入', async () => {
    const { fetch, writes } = openRepair(`${receiptRepair}&gapId=251`);
    expect(await screen.findByRole('heading', { name: gapDetail.title })).toBeVisible();
    expect(screen.queryByText(receiptGap.title)).not.toBeInTheDocument();
    expect(screen.queryByText('订单甲')).not.toBeInTheDocument();
    const checks = fetch.mock.calls.filter(([url]) => url === readinessPath || isGapPageRead(url));
    expect(checks.map(([url]) => url)).toEqual([readinessPath, `${prefix}/data-gaps/251`]);
    expect(checks.every(([, init]) => init?.cache === 'no-store' && new Headers(init.headers).get('X-Workspace-Id') === '1')).toBe(true);
    expect(writes()).toHaveLength(0);
  });

  it.each([
    { code: 'missing_receipt_date', ref: receiptFacts[1].ref, label: '订单乙', number: '同号出库' },
    { code: 'missing_production_allocation', ref: allocationFact.ref, label: '待分配工单', number: '待分配工单' },
  ])('只读业务核对所选实时事实 $code', async ({ code, ref, label, number }) => {
    const { fetch, writes } = openRepair(`${repairRoot}&repairCode=${code}&repairRef=${ref}`, {
      permissions: ['mcp:publish', 'ingestion:quality:read'], readiness: () => Response.json(repairs([])),
    });
    expect(await screen.findByText(label)).toBeVisible();
    expect(screen.getByText(number)).toBeVisible();
    expect(screen.queryByText('订单甲')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '登记 Data Gap' })).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([url]) => isGapPageRead(url))).toBe(false);
    expect(writes()).toHaveLength(0);
  });

  it('写权者须主动打开登记并人工确认，事实只预填可读的业务信息', async () => {
    const { user, writes } = openRepair(`${receiptRepair}&repairRef=${receiptFacts[1].ref}`, {
      permissions: ['mcp:publish', 'ingestion:gap:write'],
    });
    expect(await screen.findByText('订单乙')).toBeVisible();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '登记 Data Gap' }));
    const drawer = within(await screen.findByRole('dialog', { name: '登记 Data Gap' }));
    expect(drawer.getByLabelText('缺口类型')).toHaveValue('missing_receipt_date');
    expect(drawer.getByLabelText<HTMLTextAreaElement>('影响范围').value).toContain('订单乙');
    expect(drawer.queryByLabelText('目标原始表')).not.toBeInTheDocument();
    expect(drawer.queryByLabelText('目标字段')).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it.each([
    { name: '缺少目标', path: receiptRepair, checked: false },
    { name: '缺少代码', path: `${repairRoot}&gapId=251`, checked: false },
    { name: '登记与事实冲突', path: `${receiptRepair}&gapId=251&repairRef=${receiptFacts[0].ref}`, checked: false },
    { name: '重复参数', path: `${receiptRepair}&gapId=251&gapId=251`, checked: false },
    { name: '非法值', path: `${receiptRepair}&gapId=-251`, checked: false },
    { name: '伪造编号', path: `${receiptRepair}&gapId=252`, checked: true },
    { name: '类型不匹配', path: `${repairRoot}&repairCode=missing_production_allocation&gapId=251`, checked: true },
  ])('拒绝 $name，不回退普通台账', async ({ path, checked }) => {
    const { fetch, writes } = openRepair(path);
    expect(await screen.findByText('无法查看指定的数据缺口修复目标。')).toBeVisible();
    expect(fetch.mock.calls.some(([url]) => url === readinessPath)).toBe(checked);
    expect(fetch.mock.calls.some(([url]) => isGapPageRead(url))).toBe(false);
    expect(writes()).toHaveLength(0);
  });

  it('工作台拒绝错空间并保持零目标请求', async () => {
    const { fetch, writes } = openRepair(`${receiptRepair.replace('workspace=1', 'workspace=2')}&gapId=251`);
    expect(await screen.findByText('403 · 无法访问链接指定的企业工作空间')).toBeVisible();
    expect(fetch.mock.calls.some(([url]) => url === readinessPath || isGapPageRead(url))).toBe(false);
    expect(fetch.mock.calls.filter(([url]) => url.startsWith(`${gapsPath}?`)).every(([, init]) =>
      new Headers(init?.headers).get('X-Workspace-Id') === '1')).toBe(true);
    expect(writes()).toHaveLength(0);
  });

  it('没有发布权限时拒绝精确修复，普通入口仍保留原读权', async () => {
    const { fetch, router, writes } = openRepair(`${receiptRepair}&gapId=251`, { permissions: ['ingestion:gap:read'] });
    expect(await screen.findByText('当前权限无法查看该数据缺口修复目标。')).toBeVisible();
    expect(screen.queryByText(receiptGap.title)).not.toBeInTheDocument();
    await act(async () => router.navigate(repairRoot));
    expect(await screen.findByRole('heading', { name: receiptGap.title })).toBeVisible();
    expect(fetch.mock.calls.some(([url]) => url === readinessPath || url === `${prefix}/data-gaps/251`)).toBe(false);
    expect(writes()).toHaveLength(0);
  });

  it.each([
    { name: '已解决', readGap: () => Response.json({ ...gapDetail, status: 'RESOLVED' }) },
    { name: '工作空间不符', readGap: () => Response.json({ ...gapDetail, workspace_id: 2 }) },
    { name: '类型不符', readGap: () => Response.json({ ...gapDetail, gap_type: 'custom' }) },
    { name: '编号不符', readGap: () => Response.json({ ...gapDetail, id: 1 }) },
    { name: '权威详情拒绝', readGap: () => new Response(null, { status: 403 }), denied: true },
  ])('就绪仍列出但详情回执 $name 时拒绝', async ({ readGap, denied }) => {
    const { fetch, writes } = openRepair(`${receiptRepair}&gapId=251`, { readGap });
    expect(await screen.findByText(denied ? '当前权限无法查看该数据缺口修复目标。' : '无法查看指定的数据缺口修复目标。')).toBeVisible();
    expect(fetch.mock.calls.some(([url]) => url === `${prefix}/data-gaps/251`)).toBe(true);
    expect(screen.queryByText(gapDetail.title)).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it('回焦、历史页签与晚到响应不保留旧事实或未保存的登记', async () => {
    let answer!: (response: Response) => void;
    const late = new Promise<Response>((resolve) => { answer = resolve; });
    const readiness = vi.fn().mockResolvedValueOnce(Response.json(repairs())).mockReturnValueOnce(late)
      .mockResolvedValue(Response.json({ repair_targets: [] }));
    const path = `${receiptRepair}&repairRef=${receiptFacts[1].ref}`;
    const { router, user, writes } = openRepair(path, {
      readiness, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    expect(await screen.findByText('订单乙')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '登记 Data Gap' }));
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readiness).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('订单乙')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await act(async () => router.navigate(`${path}&history.panel=1`));
    await act(async () => router.navigate(-1));
    expect(await screen.findByText('无法查看指定的数据缺口修复目标。')).toBeVisible();
    await act(async () => answer(Response.json(repairs())));
    expect(screen.queryByText('订单乙')).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it('同目标回焦重验时撤下表单和操作，等有效回执后恢复草稿', async () => {
    let answer!: (response: Response) => void;
    const recheck = new Promise<Response>((resolve) => { answer = resolve; });
    const readiness = vi.fn().mockResolvedValueOnce(Response.json(repairs())).mockReturnValueOnce(recheck);
    const { user, writes } = openRepair(`${receiptRepair}&repairRef=${receiptFacts[1].ref}`, {
      readiness, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '登记 Data Gap' }));
    const drawer = within(await screen.findByRole('dialog', { name: '登记 Data Gap' }));
    await user.type(drawer.getByLabelText('责任人'), '核对草稿');
    await user.type(drawer.getByLabelText('降级策略'), '待收到回单');
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readiness).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('订单乙')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '登记 Data Gap' })).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);

    await act(async () => answer(Response.json(repairs())));
    const restored = within(await screen.findByRole('dialog', { name: '登记 Data Gap' }));
    expect(restored.getByLabelText('责任人')).toHaveValue('核对草稿');
    expect(restored.getByLabelText('降级策略')).toHaveValue('待收到回单');
    expect(restored.getByRole('button', { name: '保存缺口' })).toBeEnabled();
    expect(writes()).toHaveLength(0);
  });

  it('精确登记编辑改回初始状态后，回焦采用他人新状态并只提交责任人', async () => {
    const readGap = vi.fn().mockResolvedValueOnce(Response.json(gapDetail))
      .mockImplementation(() => Response.json({ ...gapDetail, status: 'IN_PROGRESS' }));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      readGap, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      writeGap: async () => Response.json({ ...gapDetail, status: 'IN_PROGRESS', owner_name: '接班人' }),
    });
    await user.click(await screen.findByRole('button', { name: '编辑及流转' }));
    const dialog = within(await screen.findByRole('dialog'));
    await user.selectOptions(dialog.getByLabelText('处理状态'), 'IN_PROGRESS');
    await user.selectOptions(dialog.getByLabelText('处理状态'), 'OPEN');
    await user.clear(dialog.getByLabelText('责任人'));
    await user.type(dialog.getByLabelText('责任人'), '接班人');
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    const restored = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    expect(restored.getByLabelText('处理状态')).toHaveValue('IN_PROGRESS');
    await user.click(restored.getByRole('button', { name: '保存缺口' }));
    expect(writes()).toHaveLength(1);
    expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({ owner_name: '接班人' });
  });

  it('回焦后他人已保存草稿状态，再选回原状态须明确提交', async () => {
    let current = { ...gapDetail };
    const readGap = vi.fn(() => Response.json(current));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      readGap, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      writeGap: async (_method, body) => {
        current = { ...current, ...JSON.parse(body) };
        return Response.json(current);
      },
    });
    await user.click(await screen.findByRole('button', { name: '编辑及流转' }));
    const dialog = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    await user.selectOptions(dialog.getByLabelText('处理状态'), 'IN_PROGRESS');
    current = { ...current, status: 'IN_PROGRESS' };
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    const restored = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    expect(restored.getByLabelText('处理状态')).toHaveValue('IN_PROGRESS');
    await user.selectOptions(restored.getByLabelText('处理状态'), 'OPEN');
    expect(restored.getByLabelText('处理状态')).toHaveValue('OPEN');
    await user.click(restored.getByRole('button', { name: '保存缺口' }));
    expect(await screen.findByText('数据缺口已更新')).toBeVisible();
    expect(writes()).toHaveLength(1);
    expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({ status: 'OPEN' });
  });

  it('回焦后清除与新回执相同的责任人和影响范围，再次回焦不恢复旧值', async () => {
    let current = { ...gapDetail };
    const readGap = vi.fn(() => Response.json(current));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      readGap, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '编辑及流转' }));
    const dialog = within(await screen.findByRole('dialog'));
    await user.clear(dialog.getByLabelText('责任人'));
    await user.type(dialog.getByLabelText('责任人'), '接班人');
    await user.clear(dialog.getByLabelText('影响范围'));
    await user.type(dialog.getByLabelText('影响范围'), '本周发货');
    current = { ...current, owner_name: '接班人', affected_scope: '本周发货' };
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    await screen.findByRole('dialog', { name: '编辑数据缺口' });
    current = { ...current, owner_name: '经理', affected_scope: '当日发货' };
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(3));
    const restored = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    expect(restored.getByLabelText('责任人')).toHaveValue('经理');
    expect(restored.getByLabelText('影响范围')).toHaveValue('当日发货');
    expect(restored.getByRole('button', { name: '保存缺口' })).toBeDisabled();
    expect(writes()).toHaveLength(0);
  });

  it('回焦后保留未兑现草稿，改回最新回执的责任人时不发送空补丁', async () => {
    const readGap = vi.fn().mockResolvedValueOnce(Response.json(gapDetail))
      .mockImplementation(() => Response.json({ ...gapDetail, owner_name: '经理' }));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      readGap, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '编辑及流转' }));
    const dialog = within(await screen.findByRole('dialog'));
    await user.clear(dialog.getByLabelText('责任人'));
    await user.type(dialog.getByLabelText('责任人'), '接班人');
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    const restored = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    expect(restored.getByLabelText('责任人')).toHaveValue('接班人');
    await user.clear(restored.getByLabelText('责任人'));
    await user.type(restored.getByLabelText('责任人'), '经理');
    const save = restored.getByRole('button', { name: '保存缺口' });
    expect(save).toBeDisabled();
    await act(async () => { fireEvent.submit(save.closest('form')!); });
    expect(writes()).toHaveLength(0);
    expect(screen.queryByText('数据缺口已更新')).not.toBeInTheDocument();
  });

  it('精确登记编辑等待详情回执，恢复修改过的字段并采用最新的未修改字段', async () => {
    let answer!: (response: Response) => void;
    const recheck = new Promise<Response>((resolve) => { answer = resolve; });
    const readGap = vi.fn().mockResolvedValueOnce(Response.json(gapDetail)).mockReturnValueOnce(recheck);
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      readGap, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '编辑及流转' }));
    const owner = within(await screen.findByRole('dialog')).getByLabelText('责任人');
    await user.clear(owner);
    await user.type(owner, '接班人');
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(gapDetail.title)).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    await act(async () => answer(Response.json({ ...gapDetail, title: '当前缺口标题' })));
    const restored = within(await screen.findByRole('dialog', { name: '编辑数据缺口' }));
    expect(restored.getByLabelText('责任人')).toHaveValue('接班人');
    expect(restored.getByLabelText('缺口标题')).toHaveValue('当前缺口标题');
    expect(writes()).toHaveLength(0);
  });

  it('回焦开始即拒绝等待回执期间旧表单的提交', async () => {
    const readiness = vi.fn().mockResolvedValueOnce(Response.json(repairs()))
      .mockReturnValueOnce(new Promise<Response>(() => {}));
    const { user, writes } = openRepair(`${receiptRepair}&repairRef=${receiptFacts[1].ref}`, {
      readiness, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '登记 Data Gap' }));
    const drawer = within(await screen.findByRole('dialog'));
    await user.type(drawer.getByLabelText('责任人'), '经办人');
    await user.type(drawer.getByLabelText('降级策略'), '暂缓结案');
    const form = drawer.getByRole('button', { name: '保存缺口' }).closest('form')!;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      fireEvent.submit(form);
    });
    await waitFor(() => expect(readiness).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it('回焦无法读取时区分连接失败、失权和失效地址，授权恢复后不复活旧草稿', async () => {
    const readiness = vi.fn()
      .mockResolvedValueOnce(Response.json(repairs()))
      .mockRejectedValueOnce(new TypeError('fixture offline'))
      .mockResolvedValueOnce(new Response(null, { status: 403 }))
      .mockResolvedValueOnce(Response.json(repairs([], [])))
      .mockImplementation(async () => Response.json(repairs()));
    const { user, writes } = openRepair(`${receiptRepair}&repairRef=${receiptFacts[1].ref}`, {
      readiness, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '登记 Data Gap' }));
    await user.type(within(await screen.findByRole('dialog')).getByLabelText('责任人'), '失权前草稿');
    for (const message of [
      '暂时无法核验数据缺口修复目标，请重试。',
      '当前权限无法查看该数据缺口修复目标。',
      '无法查看指定的数据缺口修复目标。',
    ]) {
      act(() => window.dispatchEvent(new Event('focus')));
      expect(await screen.findByText(message)).toBeVisible();
      expect(screen.queryByText('订单乙')).not.toBeInTheDocument();
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '登记 Data Gap' })).not.toBeInTheDocument();
    }
    act(() => window.dispatchEvent(new Event('focus')));
    const register = await screen.findByRole('button', { name: '登记 Data Gap' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await user.click(register);
    expect(within(await screen.findByRole('dialog')).getByLabelText('责任人')).toHaveValue('');
    expect(writes()).toHaveLength(0);
  });

  it('切换同号事实后，晚到的旧目标重验不复活原草稿', async () => {
    let answer!: (response: Response) => void;
    const late = new Promise<Response>((resolve) => { answer = resolve; });
    const readiness = vi.fn().mockResolvedValueOnce(Response.json(repairs())).mockReturnValueOnce(late)
      .mockImplementation(async () => Response.json(repairs()));
    const path = `${receiptRepair}&repairRef=`;
    const { router, user, writes } = openRepair(path + receiptFacts[1].ref, {
      readiness, permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
    });
    await user.click(await screen.findByRole('button', { name: '登记 Data Gap' }));
    await user.type(within(await screen.findByRole('dialog')).getByLabelText('责任人'), '旧目标草稿');
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readiness).toHaveBeenCalledTimes(2));
    await act(async () => router.navigate(path + receiptFacts[0].ref));
    expect(await screen.findByText('订单甲')).toBeVisible();
    await act(async () => answer(Response.json(repairs())));
    expect(screen.queryByText('订单乙')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await act(async () => router.navigate(-1));
    expect(await screen.findByText('订单乙')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '登记 Data Gap' }));
    expect(within(await screen.findByRole('dialog')).getByLabelText('责任人')).toHaveValue('');
    expect(writes()).toHaveLength(0);
  });

  it.each([
    { method: 'PATCH', action: '编辑及流转', submit: '保存缺口', message: '数据缺口已结案' },
    { method: 'DELETE', action: '删除', submit: '确认删除', message: '数据缺口已删除' },
  ])('精确目标 $method 成功后展示回执且最多写入一次', async ({ method, action, submit, message }) => {
    let answer!: () => void;
    const commit = new Promise<void>((resolve) => { answer = resolve; });
    let completed = false;
    const writeGap = vi.fn(async (actualMethod: string, body: string) => {
      expect(actualMethod).toBe(method);
      if (method === 'PATCH') expect(JSON.parse(body)).toMatchObject({ status: 'RESOLVED' });
      await commit;
      completed = true;
      return method === 'DELETE' ? new Response(null, { status: 204 }) : Response.json({ ...gapDetail, status: 'RESOLVED' });
    });
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      readiness: () => Response.json(repairs(completed ? [] : [251])),
      readGap: () => !completed ? Response.json(gapDetail) : method === 'DELETE'
        ? new Response(null, { status: 404 }) : Response.json({ ...gapDetail, status: 'RESOLVED' }),
      writeGap,
    });
    await user.click(await screen.findByRole('button', { name: action }));
    const dialog = within(await screen.findByRole('dialog'));
    if (method === 'PATCH') await user.selectOptions(dialog.getByLabelText('处理状态'), 'RESOLVED');
    const button = dialog.getByRole('button', { name: submit });
    await user.dblClick(button);
    expect(writeGap).toHaveBeenCalledTimes(1);
    await act(async () => answer());

    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.queryByText(gapDetail.title)).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(screen.queryByText('无法查看指定的数据缺口修复目标。')).not.toBeInTheDocument();
    expect(writes().map(([url, init]) => [url, init?.method])).toEqual([[`${gapsPath}/251?require_unresolved=true`, method]]);
  });

  it('切换目标后忽略旧缺口迟到的删除回执', async () => {
    let answer!: (response: Response) => void;
    const late = new Promise<Response>((resolve) => { answer = resolve; });
    const { router, user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      writeGap: () => late,
    });
    await user.click(await screen.findByRole('button', { name: '删除' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '确认删除' }));
    await waitFor(() => expect(writes()).toHaveLength(1));
    await act(async () => router.navigate(`${receiptRepair}&repairRef=${receiptFacts[0].ref}`));
    expect(await screen.findByText('订单甲')).toBeVisible();
    await act(async () => answer(new Response(null, { status: 204 })));
    expect(screen.getByText('订单甲')).toBeVisible();
    expect(screen.queryByText('数据缺口已删除')).not.toBeInTheDocument();
    expect(screen.queryByText(gapDetail.title)).not.toBeInTheDocument();
    expect(writes()).toHaveLength(1);
  });

  it.each([
    { method: 'PATCH', action: '编辑及流转', submit: '保存缺口', message: '数据缺口已结案' },
    { method: 'DELETE', action: '删除', submit: '确认删除', message: '数据缺口已删除' },
  ])('精确目标 $method 回执与回焦交错时，先读到终态仍能收取成功回执', async ({ method, action, submit, message }) => {
    let release!: () => void;
    const responseGate = new Promise<void>((resolve) => { release = resolve; });
    const terminal = { ...gapDetail, status: 'RESOLVED' };
    let committed = false;
    const readiness = vi.fn(() => Response.json(repairs(committed ? [] : [251])));
    const readGap = vi.fn(() => !committed ? Response.json(gapDetail) : method === 'DELETE'
      ? new Response(null, { status: 404 }) : Response.json(terminal));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      readiness, readGap,
      writeGap: async (actualMethod, body) => {
        expect(actualMethod).toBe(method);
        if (method === 'PATCH') expect(JSON.parse(body)).toMatchObject({ status: 'RESOLVED' });
        committed = true;
        await responseGate;
        return method === 'DELETE' ? new Response(null, { status: 204 }) : Response.json(terminal);
      },
    });
    await user.click(await screen.findByRole('button', { name: action }));
    const dialog = within(await screen.findByRole('dialog'));
    if (method === 'PATCH') await user.selectOptions(dialog.getByLabelText('处理状态'), 'RESOLVED');
    await user.click(dialog.getByRole('button', { name: submit }));
    await waitFor(() => expect(committed).toBe(true));

    for (const count of [2, 3]) {
      act(() => window.dispatchEvent(new Event('focus')));
      await waitFor(() => expect(readiness).toHaveBeenCalledTimes(count));
      await screen.findByText(/正在等待数据缺口操作回执|无法查看指定的数据缺口修复目标/);
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.queryByText(gapDetail.title)).not.toBeInTheDocument();
    }
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    await act(async () => release());
    expect(await screen.findByText(message)).toBeVisible();
    expect(readGap).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('无法查看指定的数据缺口修复目标。')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(writes().map(([url, init]) => [url, init?.method])).toEqual([[`${gapsPath}/251?require_unresolved=true`, method]]);
  });

  it('删除失败与回焦交错且登记仍有效时，保留确认和错误，允许人工重试', async () => {
    let respond!: (response: Response) => void;
    let deleted = false;
    const readiness = vi.fn(() => Response.json(repairs(deleted ? [] : [251])));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:write'],
      readiness,
      readGap: () => deleted ? new Response(null, { status: 404 }) : Response.json(gapDetail),
      writeGap: () => new Promise<Response>((resolve) => { respond = resolve; }),
    });
    await user.click(await screen.findByRole('button', { name: '删除' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '确认删除' }));
    await waitFor(() => expect(writes()).toHaveLength(1));
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readiness).toHaveBeenCalledTimes(2));
    await act(async () => respond(Response.json({ detail: '暂时无法删除' }, { status: 409 })));
    const retry = within(await screen.findByRole('dialog', { name: '删除数据缺口' }));
    expect(await retry.findByText('暂时无法删除')).toBeVisible();
    expect(retry.getByRole('button', { name: '确认删除' })).toBeEnabled();
    expect(screen.queryByText('数据缺口已删除')).not.toBeInTheDocument();
    await user.click(retry.getByRole('button', { name: '确认删除' }));
    expect(writes()).toHaveLength(2);
    deleted = true;
    await act(async () => respond(new Response(null, { status: 204 })));
    expect(await screen.findByText('数据缺口已删除')).toBeVisible();
  });

  it('回焦与选中文件交错时，隐藏表单并保持零写入，授权后手动提交同一文件且失败可重试', async () => {
    let respond!: (response: Response) => void;
    const readGap = vi.fn<() => Response | Promise<Response>>(() => Response.json(gapDetail))
      .mockReturnValueOnce(Response.json(gapDetail))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { respond = resolve; }));
    const file = new File(['shipment_no,signed_date\nSH-02,2026-05-17'], '本次回单.csv', { type: 'text/csv' });
    const uploadGap = vi.fn<(form: FormData) => Promise<Response>>(async () => Response.json({ row_count: 1 }))
      .mockResolvedValueOnce(Response.json({ detail: '补录暂未完成' }, { status: 409 }));
    const { user, writes } = openRepair(`${receiptRepair}&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:upload'],
      readGap, uploadGap,
    });
    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const drawer = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    await user.upload(drawer.getByLabelText('补录文件'), file);
    const oldForm = drawer.getByRole('button', { name: '上传并落仓' }).closest('form')!;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      fireEvent.submit(oldForm);
    });
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByText(file.name, { exact: false })).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
    await act(async () => respond(Response.json(gapDetail)));
    const restored = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(restored.getByText(file.name, { exact: false })).toBeVisible();
    expect(writes()).toHaveLength(0);
    await user.click(restored.getByRole('button', { name: '上传并落仓' }));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(3));
    const rechecked = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(await rechecked.findByText('补录暂未完成')).toBeVisible();
    expect(rechecked.getByText(file.name, { exact: false })).toBeVisible();
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(readGap).toHaveBeenCalledTimes(4));
    const retry = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(retry.getByText('补录暂未完成')).toBeVisible();
    expect(retry.getByText(file.name, { exact: false })).toBeVisible();
    expect(writes()).toHaveLength(1);
    await user.click(retry.getByRole('button', { name: '上传并落仓' }));
    expect(await screen.findByText('补录已落仓，体检结果自动刷新')).toBeVisible();
    expect(uploadGap).toHaveBeenCalledTimes(2);
    for (const [form] of uploadGap.mock.calls) expect(form.get('file')).toBe(file);
    expect(writes().map(([url, init]) => [url, init?.method])).toEqual([
      [`${gapsPath}/251/supplements?require_unresolved=true`, 'POST'], [`${gapsPath}/251/supplements?require_unresolved=true`, 'POST'],
    ]);
  });

  it.each(['拒绝', '切换目标', '取消'] as const)('选中文件后%s会清空补录草稿', async (reason) => {
    const readiness = vi.fn(() => Response.json(repairs()));
    const path = `${receiptRepair}&gapId=251`;
    const file = new File(['shipment_no,signed_date\nSH-02,2026-05-17'], '旧回单.csv');
    const { router, user, writes } = openRepair(path, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:upload'], readiness,
    });
    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const drawer = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    await user.upload(drawer.getByLabelText('补录文件'), file);
    if (reason === '拒绝') {
      readiness.mockReturnValueOnce(new Response(null, { status: 403 }));
      act(() => window.dispatchEvent(new Event('focus')));
      expect(await screen.findByText('当前权限无法查看该数据缺口修复目标。')).toBeVisible();
      act(() => window.dispatchEvent(new Event('focus')));
    } else if (reason === '切换目标') {
      await act(async () => router.navigate(`${receiptRepair}&repairRef=${receiptFacts[0].ref}`));
      expect(await screen.findByText('订单甲')).toBeVisible();
      await act(async () => router.navigate(-1));
    } else {
      await user.click(drawer.getByRole('button', { name: '取消' }));
      await user.click(await screen.findByRole('button', { name: '舍弃' }));
    }
    expect(await screen.findByRole('button', { name: '上传补录' })).toBeVisible();
    expect(screen.queryByRole('dialog', { name: '上传补录文件' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '上传补录' }));
    const fresh = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(fresh.queryByText(file.name, { exact: false })).not.toBeInTheDocument();
    expect(fresh.getByLabelText('补录文件')).toHaveValue('');
    await user.click(fresh.getByRole('button', { name: '上传并落仓' }));
    expect(writes()).toHaveLength(0);
  });

  it('自定义缺口改绑字段后，选中文件不能继续用于新的补录目标', async () => {
    const original = { ...gapDetail, gap_type: 'custom', target_table: 'raw_shipments', target_field: 'signed_quantity' };
    const changed = { ...original, title: '补录目标已变更', target_field: 'shipped_quantity' };
    const readGap = vi.fn(() => Response.json(changed)).mockReturnValueOnce(Response.json(original));
    const { user, writes } = openRepair(`${repairRoot}&repairCode=custom&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:upload'], readGap,
      readiness: () => Response.json({ repair_targets: [{ code: 'custom', gap_ids: [251], facts: [] }] }),
    });
    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const drawer = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    const file = new File(['document_no,supplement_value\nSH-02,3'], '补录旧字段.csv');
    await user.upload(drawer.getByLabelText('补录文件'), file);
    act(() => window.dispatchEvent(new Event('focus')));
    expect(await screen.findByRole('heading', { name: changed.title })).toBeVisible();
    expect(screen.queryByRole('dialog', { name: '上传补录文件' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '上传补录' }));
    const fresh = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(fresh.queryByText(file.name, { exact: false })).not.toBeInTheDocument();
    expect(fresh.getByLabelText('补录文件')).toHaveValue('');
    expect(writes()).toHaveLength(0);
  });

  it('上传携带选文件时核对的版本，锁内冲突后重验且必须重选文件', async () => {
    const original = { ...gapDetail, gap_type: 'custom', target_table: 'raw_shipments',
      target_field: 'signed_quantity', supplement_target_revision: '251:0' };
    const changed = { ...original, title: '已重新核对的目标', target_field: 'shipped_quantity',
      supplement_target_revision: '251:17' };
    const readGap = vi.fn(() => Response.json(changed)).mockImplementationOnce(() => Response.json(original));
    const uploadGap = vi.fn<(form: FormData) => Promise<Response>>(async () => Response.json({}))
      .mockResolvedValueOnce(Response.json({ detail: '补录目标已变更，请重新核对并选择文件' }, { status: 409 }));
    const { user, writes } = openRepair(`${repairRoot}&repairCode=custom&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:upload'], readGap, uploadGap,
      readiness: () => Response.json({ repair_targets: [{ code: 'custom', gap_ids: [251], facts: [] }] }),
    });
    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const drawer = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    const oldFile = new File(['document_no,supplement_value\nSH-02,3'], '签收数量.csv');
    await user.upload(drawer.getByLabelText('补录文件'), oldFile);
    await user.click(drawer.getByRole('button', { name: '上传并落仓' }));
    await waitFor(() => expect(uploadGap).toHaveBeenCalledTimes(1));
    expect(uploadGap.mock.calls[0][0].get('supplement_target_revision')).toBe('251:0');
    expect(uploadGap.mock.calls[0][0].get('file')).toBe(oldFile);
    expect(await screen.findByRole('heading', { name: changed.title })).toBeVisible();
    expect(screen.getByText('补录目标已变更，请重新核对并选择文件')).toBeVisible();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '上传补录' }));
    const fresh = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    expect(fresh.getByLabelText('补录文件')).toHaveValue('');
    expect(fresh.queryByText(oldFile.name, { exact: false })).not.toBeInTheDocument();
    await user.click(fresh.getByRole('button', { name: '上传并落仓' }));
    expect(writes()).toHaveLength(1);
    const file = new File(['document_no,supplement_value\nSH-02,5'], '发货数量.csv');
    await user.upload(fresh.getByLabelText('补录文件'), file);
    await user.click(fresh.getByRole('button', { name: '上传并落仓' }));
    await waitFor(() => expect(uploadGap).toHaveBeenCalledTimes(2));
    expect(uploadGap.mock.calls[1][0].get('supplement_target_revision')).toBe('251:17');
    expect(uploadGap.mock.calls[1][0].get('file')).toBe(file);
  });

  it('复核发现目标换回原字段时仍撤下曾选的文件', async () => {
    const original = { ...gapDetail, gap_type: 'custom', target_table: 'raw_shipments',
      target_field: 'signed_quantity', supplement_target_revision: '251:0' };
    const updated = { ...original, title: '已核验换回原字段', supplement_target_revision: '251:19' };
    const readGap = vi.fn(() => Response.json(updated)).mockReturnValueOnce(Response.json(original));
    const { user, writes } = openRepair(`${repairRoot}&repairCode=custom&gapId=251`, {
      permissions: ['mcp:publish', 'ingestion:gap:read', 'ingestion:gap:upload'], readGap,
      readiness: () => Response.json({ repair_targets: [{ code: 'custom', gap_ids: [251], facts: [] }] }),
    });
    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const drawer = within(await screen.findByRole('dialog', { name: '上传补录文件' }));
    await user.upload(drawer.getByLabelText('补录文件'), new File(['旧值'], '旧字段.csv'));
    act(() => window.dispatchEvent(new Event('focus')));
    expect(await screen.findByRole('heading', { name: updated.title })).toBeVisible();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it.each(['正常', '切换目标', '历史页签', '隐藏', '回焦失效', '离开页面'] as const)(
    '模板下载遇到%s时仅交付当前目标且完成前保留取消信号',
    async (scenario) => {
      let respond!: (response: Response) => void;
      let finishBlob!: (blob: Blob) => void;
      const response = new Response('template');
      const blob = vi.spyOn(response, 'blob')
        .mockImplementation(() => new Promise<Blob>((resolve) => { finishBlob = resolve; }));
      const template = vi.fn<(signal?: AbortSignal | null) => Promise<Response>>(
        () => new Promise<Response>((resolve) => { respond = resolve; }),
      );
      const readiness = vi.fn(() => Response.json(repairs()));
      const createUrl = vi.fn(() => 'blob:gap-template');
      vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: createUrl, revokeObjectURL: vi.fn() }));
      const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
      const path = `${receiptRepair}&gapId=251`;
      const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
      try {
        const { user, router } = openRepair(path, { downloadTemplate: template, readiness });
        await user.click(await screen.findByRole('button', { name: '下载 Excel 补录模板' }));
        await waitFor(() => expect(template).toHaveBeenCalledTimes(1));
        expect(template.mock.calls[0][0]?.aborted).toBe(false);
        // 至少覆盖一次 HTTP 返回后、Blob 仍未读完的切换。
        const streaming = scenario === '正常' || scenario === '切换目标' || scenario === '隐藏';
        if (streaming) {
          await act(async () => respond(response));
          expect(blob).toHaveBeenCalledTimes(1);
        }
        if (scenario === '切换目标') await act(async () => router.navigate(`${receiptRepair}&repairRef=${receiptFacts[0].ref}`));
        if (scenario === '历史页签') await act(async () => router.navigate(`${path}&history.panel=1`));
        if (scenario === '离开页面') await act(async () => router.navigate('/'));
        if (scenario === '隐藏') {
          visibility.mockReturnValue('hidden');
          act(() => document.dispatchEvent(new Event('visibilitychange')));
        }
        if (scenario === '回焦失效') {
          readiness.mockReturnValue(Response.json(repairs([])));
          act(() => window.dispatchEvent(new Event('focus')));
        }
        expect(template.mock.calls[0][0]?.aborted).toBe(scenario !== '正常');
        await act(async () => {
          if (streaming) finishBlob(new Blob(['模板']));
          else respond(response);
        });
        expect(createUrl).toHaveBeenCalledTimes(scenario === '正常' ? 1 : 0);
        expect(click).toHaveBeenCalledTimes(scenario === '正常' ? 1 : 0);
        if (scenario === '正常') expect(await screen.findByText('补录模板已导出')).toBeVisible();
      } finally {
        click.mockRestore();
        visibility.mockRestore();
      }
    },
  );
});

function summary(id: number, supplemented: boolean, issueCount: number): QualityRun {
  const pass_rate = supplemented ? 100 : 75;
  return {
    id, workspace_id: 1, alignment_rate: pass_rate, overall_score: pass_rate,
    created_at: '2026-05-17T00:00:00Z',
    issues: supplemented ? [] : Array.from({ length: issueCount }, (_, index) => ({
      ...issue, id: index + 1, raw_doc_no: String(index + 2).padStart(4, '0'),
    })),
    dimensions: dimensions.map(([code, name]) => ({
      code, name, pass_rate, total_count: 4, issue_count: supplemented ? 0 : 1,
    })),
  };
}

function setup({ admin = true, issueCount = 1, permissions = [], loadLatest, initial, beforeCheck }: {
  admin?: boolean; issueCount?: number; permissions?: string[]; loadLatest?: () => Promise<Response>;
  initial?: { run: QualityRun; gap: DataGap }; beforeCheck?: () => Promise<void>;
} = {}) {
  let saved: Reconciliation = { ...question };
  let ledger: DataGap[] = initial ? [initial.gap] : [];
  let run: QualityRun | null = initial?.run ?? null;
  const fetch = vi.fn(async (path: string, options?: RequestInit) => {
    const method = options?.method ?? 'GET';
    const body = typeof options?.body === 'string' ? JSON.parse(options.body) : undefined;
    if (path === '/api/v1/auth/me') return Response.json({
      username: '经办人', workspace_id: 1, user_id: 2, is_fde_admin: admin, permissions,
    });
    if (path === '/api/v1/workspaces') return Response.json([{ id: 1, name: '一厂', code: 'factory-a' }]);
    if (path === `${prefix}/quality/checks/latest`) return loadLatest ? loadLatest() : Response.json(run);
    if (path === `${prefix}/quality/checks` && method === 'POST') {
      await beforeCheck?.();
      run = summary((run?.id ?? 0) + 1, ledger.some((item) => item.supplement_row_count > 0), issueCount);
      return Response.json(run);
    }
    if (path === `${prefix}/quality/reconciliation?run_id=1`) return Response.json([saved]);
    if (path === `${prefix}/quality/reconciliation` || path === `${prefix}/quality/reconciliation?run_id=${run?.id}`) return Response.json([]);
    if (path === `${prefix}/quality/reconciliation/1` && method === 'PATCH') {
      saved = { ...saved, ...body, status: 'CONFIRMED' };
      return Response.json(saved);
    }
    if (path === `${prefix}/data-gaps`) {
      if (method === 'POST' && !body.title) return Response.json({ detail: '请填写缺口标题' }, { status: 422 });
      if (method === 'POST' && body.target_table === 'raw_shipments' && body.target_field === 'shipment_no') {
        return Response.json({ detail: '自定义缺口须绑定当前工作空间的原始表和有效目标字段' }, { status: 422 });
      }
      if (method === 'POST') ledger = [{ ...body, id: 1, status: 'OPEN', supplement_row_count: 0, supplement_table: null }];
      return Response.json(method === 'POST' ? ledger[0] : ledger);
    }
    if (path === `${prefix}/data-gaps/1` && method === 'PATCH') {
      ledger = [{ ...ledger[0], ...body }];
      return Response.json(ledger[0]);
    }
    if (path === `${prefix}/data-gaps/1` && method === 'DELETE') {
      ledger = [];
      return new Response(null, { status: 204 });
    }
    if (path === `${prefix}/data-gaps/1/supplements` && method === 'POST') {
      expect((options?.body as FormData).get('file')).toBeInstanceOf(File);
      ledger = [{ ...ledger[0], supplement_row_count: 1, supplement_table: 'supplement_receipts_1' }];
      if (run) run = summary(run.id + 1, true, issueCount);
      return Response.json(ledger[0]);
    }
    return Response.json({ detail: '请求未识别' }, { status: 404 });
  });
  vi.stubGlobal('fetch', fetch);
  sessionStorage.setItem('makb.session', 'session');
  render(<MemoryRouter initialEntries={['/data/quality']}><App /></MemoryRouter>);
  return { user: userEvent.setup(), fetch };
}

describe('体检与 Data Gap', () => {
  it.each([
    { label: '重复单号登记不绑定业务主键', row: { ...issue, dimension: 'uniqueness', issue_type: 'duplicate_document',
      field_name: 'shipment_no', plain_summary: '发货单号在本台账重复，请核对源单。' }, target: [null, null] },
    { label: '可补录异常保留原始表及字段绑定', row: issue, target: [issue.table_name, issue.field_name] },
  ])('$label', async ({ row, target }) => {
    const initial = { ...summary(1, false, 1), issues: [row] };
    const { user, fetch } = setup({ initial: { run: initial, gap: receiptGap } });
    await user.click(await screen.findByRole('tab', { name: '字段体检明细' }));
    await user.click(await screen.findByRole('button', { name: '登记缺口' }));
    const drawer = within(await screen.findByRole('dialog', { name: '登记 Data Gap' }));
    expect(drawer.getByLabelText('缺口标题')).toHaveValue(row.plain_summary);
    expect(drawer.getByLabelText<HTMLTextAreaElement>('影响范围').value).toContain(row.raw_doc_no);
    await user.type(drawer.getByLabelText('责任人'), '合成经办');
    await user.type(drawer.getByLabelText('降级策略'), '核对源单后整理');
    await user.click(drawer.getByRole('button', { name: '保存缺口' }));
    await waitFor(() => expect(fetch.mock.calls.some(([url, options]) =>
      url === `${prefix}/data-gaps` && options?.method === 'POST')).toBe(true));
    const post = fetch.mock.calls.find(([url, options]) => url === `${prefix}/data-gaps` && options?.method === 'POST')![1];
    expect(JSON.parse(String(post?.body))).toMatchObject({ target_table: target[0], target_field: target[1] });
    expect(await screen.findByText('已登记数据缺口')).toBeVisible();
  });

  it('在字段明细内呈现体检结果的加载状态和请求错误', async () => {
    let respond!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { respond = resolve; });
    const { user } = setup({ loadLatest: () => pending });
    const details = within(await screen.findByRole('tabpanel', { name: '字段体检明细' }));
    const summary = within(screen.getByRole('region', { name: '六维合格率' }));
    expect(details.getByRole('status')).toHaveTextContent('正在加载');
    expect(summary.getByText('正在读取合格率…')).toBeVisible();
    respond(Response.json({ detail: '暂时无法读取体检结果' }, { status: 503 }));
    expect(await details.findByRole('alert')).toHaveTextContent('暂时无法读取体检结果');
    expect(summary.getByText('合格率暂不可用。')).toBeVisible();
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    await user.click(screen.getByRole('tab', { name: '白话核对单' }));
    expect(summary.getByText('合格率暂不可用。')).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('分批渲染大量异常并能定位后续单据', async () => {
    const { user } = setup({ issueCount: 102 });
    await user.click(await screen.findByRole('button', { name: '执行六维质量体检' }));
    const table = within(await screen.findByRole('table'));
    expect(table.getAllByRole('row')).toHaveLength(21);
    await user.click(screen.getByTitle('6'));
    expect(table.getAllByRole('row')).toHaveLength(3);
    expect(table.getByText('0103')).toBeVisible();
    expect(screen.getByTitle('下一页')).toHaveAttribute('aria-disabled', 'true');
  });

  it('从正式路由执行体检、定位原单并持久提交核对选择', async () => {
    const { user, fetch } = setup();
    const run = await screen.findByRole('button', { name: '执行六维质量体检' });
    await screen.findByText('执行质量体检后，可在此定位待核对单据。');
    await user.click(run);
    expect((await screen.findByText('0002')).closest('td')).toHaveClass('tabular');
    expect(screen.getAllByRole('progressbar')).toHaveLength(6);
    await user.click(screen.getByRole('tab', { name: '白话核对单' }));
    await user.click(await screen.findByRole('radio', { name: question.options[0] }));
    await user.type(screen.getByRole('textbox', { name: '经办人说明（选填）' }), '已查阅回单');
    await user.click(screen.getByRole('button', { name: '保存确认' }));
    expect(await screen.findByText('已确认')).toBeVisible();
    const request = fetch.mock.calls.find(([path, options]) =>
      path.endsWith('/reconciliation/1') && options?.method === 'PATCH',
    )?.[1];
    expect(JSON.parse(String(request?.body))).toEqual({
      selected_option: question.options[0], business_note: '已查阅回单',
    });
  });

  it('登记缺口、流转状态、回传补录并重新体检', async () => {
    const { user } = setup();
    const tabs = await screen.findByRole('tablist', { name: '体检与核对' });
    expect(within(tabs).getAllByRole('tab').map((tab) => tab.textContent)).toEqual(['字段体检明细', '白话核对单', '源头整改建议单']);
    await user.click(screen.getByRole('button', { name: '执行六维质量体检' }));
    await screen.findByRole('region', { name: '六维合格率' });
    await user.click(within(tabs).getByRole('tab', { name: '白话核对单' }));
    expect(await screen.findByRole('radio', { name: question.options[0] })).toBeVisible();
    const rates = screen.getByRole('region', { name: '六维合格率' });
    const overview = within(screen.getByLabelText('质量与缺口概况'));
    expect(within(rates).getAllByRole('progressbar')).toHaveLength(6);
    expect(rates).toBeVisible();
    expect(rates.compareDocumentPosition(tabs) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(overview.getByText('跨表关联对齐率')).toBeVisible();
    expect(overview.getByText('75%')).toBeVisible();
    expect(overview.getByText('已登记 Data Gap 数量')).toBeVisible();

    const ledger = await screen.findByRole('region', { name: 'Data Gap 与极简补录' });
    expect(screen.getByRole('tabpanel', { name: '白话核对单' }).compareDocumentPosition(ledger) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await user.click(within(ledger).getByRole('button', { name: '登记 Data Gap' }));
    const registration = within(await screen.findByRole('dialog'));
    await user.type(registration.getByLabelText('缺口标题'), '客户签收记录待补');
    await user.type(registration.getByLabelText('影响范围'), '仓库本月发货');
    await user.type(registration.getByLabelText('降级策略'), '签收日期空缺时标明受影响订单');
    await user.type(registration.getByLabelText('责任人'), '仓库经办人');
    await user.click(registration.getByRole('button', { name: '保存缺口' }));

    expect(await screen.findByText('客户签收记录待补')).toBeVisible();
    expect(overview.getByText('1')).toBeVisible();
    expect(within(tabs).getByRole('tab', { name: '白话核对单', selected: true })).toBeVisible();
    await user.click(screen.getByRole('button', { name: '编辑及流转' }));
    const editor = within(await screen.findByRole('dialog'));
    await user.selectOptions(editor.getByLabelText('处理状态'), 'IN_PROGRESS');
    await user.click(editor.getByRole('button', { name: '保存缺口' }));
    expect(await screen.findByText('处理中')).toBeVisible();

    await user.click(screen.getByRole('button', { name: '上传补录' }));
    const upload = within(await screen.findByRole('dialog'));
    await user.upload(upload.getByLabelText('补录文件'), new File(['shipment_no,signed_date\nSH-02,2026-05-17'], '回单.csv'));
    fireEvent.submit(upload.getByRole('button', { name: '上传并落仓' }).closest('form')!);
    expect(await screen.findByText('1 行')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '执行六维质量体检' }));
    expect(await screen.findByText('六维质量体检已完成')).toBeVisible();
    expect(within(screen.getByLabelText('质量与缺口概况')).getByText('100%')).toBeVisible();

    await user.click(screen.getByRole('button', { name: '删除' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '确认删除' }));
    expect(await screen.findByText('当前工作空间暂无已登记的数据缺口。')).toBeVisible();
  });

  it('企业成员缺少操作权限时不请求体检与补录数据', async () => {
    const { fetch } = setup({ admin: false });
    expect(await screen.findByText('403', { exact: true })).toBeVisible();
    expect(screen.queryByRole('tab', { name: '字段体检明细' })).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([path]) => path.startsWith(prefix))).toBe(false);
  });

  it('仅获缺口权限的企业成员可直接操作独立台账', async () => {
    const { fetch } = setup({ admin: false, permissions: ['ingestion:gap:read', 'ingestion:gap:write'] });
    const ledger = await screen.findByRole('region', { name: 'Data Gap 与极简补录' });
    expect(within(ledger).getByRole('button', { name: '登记 Data Gap' })).toBeVisible();
    expect(screen.queryByRole('tablist', { name: '体检与核对' })).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([path]) => path.startsWith(`${prefix}/quality`))).toBe(false);
  });

  it('补录后自动更新对齐率、异常明细和当前白话核对单', async () => {
    const { user, fetch } = setup({
      admin: false, permissions: ['ingestion:quality:read', 'ingestion:gap:read', 'ingestion:gap:upload'],
      initial: { run: summary(1, false, 1), gap: receiptGap },
    });
    const overview = within(await screen.findByLabelText('质量与缺口概况'));
    expect(await overview.findByText('75%')).toBeVisible();
    await user.click(screen.getByRole('tab', { name: '白话核对单' }));
    expect(await screen.findByText(question.question)).toBeVisible();

    await user.click(await screen.findByRole('button', { name: '上传补录' }));
    const dialog = within(await screen.findByRole('dialog'));
    await user.upload(dialog.getByLabelText('补录文件'), new File(['shipment_no,signed_date\nSH-02,2026-05-17'], '回单.csv'));
    fireEvent.submit(dialog.getByRole('button', { name: '上传并落仓' }).closest('form')!);

    expect(await overview.findByText('100%')).toBeVisible();
    expect(screen.getByText('补录已落仓，体检结果自动刷新')).toBeVisible();
    expect(await screen.findByText('1 行')).toBeVisible();
    expect(await screen.findByText('当前没有需要经办人核对的异常。')).toBeVisible();
    const rates = within(screen.getByRole('region', { name: '六维合格率' }));
    expect(rates.getByRole('progressbar', { name: '关联对齐率' })).toHaveValue(100);
    await user.click(screen.getByRole('tab', { name: '字段体检明细' }));
    expect(screen.getByText('本次体检未发现异常。')).toBeVisible();
    expect(fetch.mock.calls.some(([path, options]) => path === `${prefix}/quality/checks` && options?.method === 'POST')).toBe(false);
  });

  it('仅有体检执行权时撤下旧结果且不请求未授权的最新结果', async () => {
    let finishCheck!: () => void;
    const checkPending = new Promise<void>((resolve) => { finishCheck = resolve; });
    const { user, fetch } = setup({
      admin: false, permissions: ['ingestion:quality:run', 'ingestion:gap:read', 'ingestion:gap:upload'],
      initial: { run: summary(1, false, 1), gap: receiptGap }, beforeCheck: () => checkPending,
    });
    const execute = await screen.findByRole('button', { name: '执行六维质量体检' });
    const overview = within(screen.getByLabelText('质量与缺口概况'));
    await user.click(execute);
    const uploadButton = await screen.findByRole('button', { name: '上传补录' });
    expect(uploadButton).toBeDisabled();
    finishCheck();
    expect(await overview.findByText('75%')).toBeVisible();

    await user.click(uploadButton);
    const dialog = within(await screen.findByRole('dialog'));
    await user.upload(dialog.getByLabelText('补录文件'), new File(['shipment_no,signed_date\nSH-02,2026-05-17'], '回单.csv'));
    fireEvent.submit(dialog.getByRole('button', { name: '上传并落仓' }).closest('form')!);

    expect(await screen.findByText('补录已落仓，体检结果自动刷新')).toBeVisible();
    expect(screen.getByText('补录已落仓，请执行体检查看最新结果。')).toBeVisible();
    expect(overview.queryByText('75%')).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([path]) => path === `${prefix}/quality/checks/latest`)).toBe(false);
    await user.click(execute);
    expect(await overview.findByText('100%')).toBeVisible();
  });

  it('关闭登记窗口后消除该次表单错误', async () => {
    await import('../src/features/ingestion/quality-and-gap/QualityAndGap');
    const { user } = setup();
    await user.click(await screen.findByRole('button', { name: '登记 Data Gap' }));
    const modal = within(await screen.findByRole('dialog'));
    await user.type(modal.getByLabelText('缺口标题'), ' ');
    await user.type(modal.getByLabelText('影响范围'), '仓库发货');
    await user.type(modal.getByLabelText('降级策略'), '提示待补签收日期');
    await user.type(modal.getByLabelText('责任人'), '仓库经办人');
    await user.click(modal.getByRole('button', { name: '保存缺口' }));
    expect(await modal.findByRole('alert')).toHaveTextContent('请填写缺口标题');
    await user.click(modal.getByRole('button', { name: '取消' }));
    const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    const confirmation = title.closest<HTMLElement>('[role="dialog"]')!;
    const confirm = within(confirmation);
    await user.click(confirm.getByRole('button', { name: '继续编辑' }));
    expect(modal.getByRole('alert')).toBeVisible();
    await waitFor(() => {
      if (title.isConnected) {
        expect(confirmation).toHaveClass('ant-zoom-leave-active');
        // jsdom 使用 rc-motion 的 WebKit 事件名，且不会自行完成 CSS 动画。
        fireEvent(confirmation, new Event('webkitAnimationEnd', { bubbles: true }));
      }
      expect(title).not.toBeInTheDocument();
    });
    await user.click(modal.getByRole('button', { name: '取消' }));
    const closing = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
    await user.click(within(closing.closest<HTMLElement>('[role="dialog"]')!).getByRole('button', { name: '舍弃' }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
