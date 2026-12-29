import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App } from 'antd';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { FormsPage } from '../src/features/ontology/open/FormsPage';
import { MetricSeries } from '../src/features/ontology/open/MetricSeries';
import { MetricVersionDiff } from '../src/features/ontology/open/MetricVersionDiff';
import { MetricsPage } from '../src/features/ontology/open/MetricsPage';
import { ObjectEditor } from '../src/features/ontology/open/ObjectEditor';
import type { Api } from '../src/lib/api';

function renderPage(page: ReactNode) {
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <App>{page}</App>
  </QueryClientProvider>);
}

async function continueEditing() {
  const title = await screen.findByText('舍弃未保存的修改？', { selector: '.ant-modal-confirm-title' });
  const confirmation = title.closest<HTMLElement>('[role="dialog"]')!;
  fireEvent.click(within(confirmation).getByRole('button', { name: '继续编辑' }));
  await waitFor(() => {
    if (confirmation.isConnected) {
      expect(confirmation).toHaveClass('ant-zoom-leave-active');
      fireEvent(confirmation, new Event('webkitAnimationEnd', { bubbles: true }));
    }
    expect(confirmation).not.toBeInTheDocument();
  });
}

describe('AC-02 开放本体', () => {
  it('关闭有草稿的轻表单时允许继续编辑或舍弃', async () => {
    const api: Api = async <T,>() => [{
      id: 7, active: true, name: '维修登记', version: 3, form_fields: ['ticket'],
      fields: [{ code: 'ticket', name: '维修单', kind: 'text', required: true }],
    }] as T;
    const user = userEvent.setup();
    renderPage(<FormsPage api={api} hasWorkspace canSubmit />);
    const open = await screen.findByRole('button', { name: '填写' });
    await user.click(open);
    const drawer = within(await screen.findByRole('dialog'));
    await user.type(drawer.getByLabelText('维修单'), 'M-007');
    await user.click(drawer.getByRole('button', { name: 'Close' }));
    await continueEditing();
    expect(drawer.getByLabelText('维修单')).toHaveValue('M-007');
    await user.click(drawer.getByRole('button', { name: /^取\s*消$/ }));
    await user.click(await screen.findByRole('button', { name: /^舍\s*弃$/ }));
    await waitFor(() => expect(screen.queryByLabelText('维修单')).toBeNull());
    await user.click(open);
    expect(await screen.findByLabelText('维修单')).toHaveValue('');
  });

  it('轻表单提交当前对象版本，失败保留草稿，重试成功后关闭', async () => {
    let submissions = 0;
    const response = vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
      if (path.startsWith('/ontology/forms?')) {
        options?.headers?.(new Headers({ 'X-Total-Count': '1' }));
        return [{ id: 7, code: 'repair', active: true, name: '维修登记', version: 3,
          form_fields: ['ticket', 'hours'], fields: [
            { code: 'ticket', name: '维修单', kind: 'text', required: true },
            { code: 'hours', name: '数值工时', kind: 'number', required: true },
            { code: 'approval', name: '审批结果', kind: 'text', required: true },
          ], relations: [], capabilities: ['Supplementable'] }];
      }
      if (++submissions === 1) throw new Error('模拟提交失败');
      return { id: 21 };
    });
    const api: Api = async <T,>(path: string, options?: Parameters<Api>[1]) => await response(path, options) as T;
    const user = userEvent.setup();
    renderPage(<FormsPage api={api} hasWorkspace canSubmit />);
    await user.click(await screen.findByRole('button', { name: '填写' }));
    const drawer = await screen.findByRole('dialog');
    expect(drawer.closest('.ant-drawer-content-wrapper')).toHaveStyle({ width: 'min(520px, 100vw)' });
    expect(within(drawer).queryByLabelText('审批结果')).toBeNull();
    await user.type(within(drawer).getByLabelText('维修单'), 'M-007');
    await user.type(within(drawer).getByLabelText('数值工时'), '3.01');
    await user.click(within(drawer).getByRole('button', { name: '提交补录' }));
    expect(await screen.findByText('暂时无法连接，请重试')).toBeVisible();
    expect(within(drawer).getByLabelText('维修单')).toHaveValue('M-007');
    expect(within(drawer).getByLabelText('数值工时')).toHaveValue('3.01');
    await waitFor(() => expect(within(drawer).getByRole('button', { name: '提交补录' })).toBeEnabled());
    await user.click(within(drawer).getByRole('button', { name: '提交补录' }));
    expect(response).toHaveBeenCalledWith('/ontology/forms/7/entries', {
      method: 'POST', body: { object_version: 3, values: { ticket: 'M-007', hours: '3.01' } },
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByText('舍弃未保存的修改？')).toBeNull();
    expect(submissions).toBe(2);
  });

  it.each(['切换开关', '添加属性'])('仅%s也能触发对象草稿保护', async (change) => {
    const api: Api = async <T,>() => [] as T;
    const close = vi.fn();
    const user = userEvent.setup();
    renderPage(<ObjectEditor api={api} objects={[]} onClose={close} onSave={vi.fn()} />);
    const drawer = within(await screen.findByRole('dialog', { name: '新建业务对象' }));
    await user.click(change === '切换开关' ? drawer.getByRole('switch') : drawer.getByRole('button', { name: /添加属性$/ }));
    await user.click(drawer.getByRole('button', { name: 'Close' }));
    await continueEditing();
    if (change === '切换开关') expect(drawer.getByRole('switch')).toHaveAttribute('aria-checked', 'false');
    else expect(drawer.getByLabelText('属性编号')).toBeVisible();
    expect(close).not.toHaveBeenCalled();
  });

  it('签字仅改变下拉口径后按 Escape 会提醒，并在成功后回焦', async () => {
    const card = {
      id: 1, name: '交付数量', active: true, owner_user_id: 7, status: 'pending',
      spec: { label: '交付数量', unit: '件', version: 1, candidates: [{ code: 'received', label: '累计签收' }] },
    };
    const response = vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
      if (path.startsWith('/ontology/metrics?')) {
        options?.headers?.(new Headers({ 'X-Total-Count': '1' }));
        return [card];
      }
      return path === '/ontology/metrics/1' ? card : [];
    });
    const api: Api = async <T,>(path: string, options?: Parameters<Api>[1]) => await response(path, options) as T;
    renderPage(<MetricsPage api={api} hasWorkspace profile={{
      workspace_id: 1, user_id: 7, username: 'owner', is_fde_admin: false,
      dept_id: 1, dept_descendants: [], role_ids: [], permissions: ['ontology:ruling:confirm'],
    }} />);
    fireEvent.click(await screen.findByRole('button', { name: '交付数量' }));
    const trigger = await screen.findByRole('button', { name: '签字生效' });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = await screen.findByRole('dialog', { name: '签字生效' });
    const drawer = within(dialog);
    fireEvent.mouseDown(drawer.getByLabelText('签字口径'));
    fireEvent.click(await screen.findByText('累计签收'));
    const effectiveDate = drawer.getByLabelText('生效日期');
    fireEvent.keyDown(effectiveDate, { key: 'Escape', code: 'Escape', keyCode: 27 });
    await continueEditing();
    expect(drawer.getByText('累计签收', { selector: '.ant-select-selection-item' })).toBeVisible();
    fireEvent.change(effectiveDate, { target: { value: '2026-12-29' } });
    fireEvent.click(drawer.getByRole('button', { name: /^确\s*认$/ }));
    await waitFor(() => expect(response).toHaveBeenCalledWith('/ontology/metrics/1/versions', {
      method: 'POST', body: { candidate: 'received', effective_on: '2026-12-29', expected_version: 0 },
    }));
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(trigger).toHaveFocus();
    fireEvent.click(trigger);
    expect(within(await screen.findByRole('dialog', { name: '签字生效' })).getByLabelText('生效日期')).toHaveValue('');
  }, 45_000);

  it('在同一区域保留两条曲线自己的生效口径与日期字段', () => {
    const base = { unit: '元', candidate: 'amount', start_on: '2026-01-01', end_on: '2026-01-31',
      data_cutoff: '2026-02-01T00:00:00Z', effective_on: '2026-01-01', version: 1, missing_rows: 0, points: [], sources: [] };
    render(<MetricSeries series={[
      { ...base, card_id: 1, name: '签约额', definition: '按合同金额合计', date_field: 'signed_date' },
      { ...base, card_id: 2, name: '净回款额', definition: '实到扣退款', date_field: 'payment_date' },
    ]} />);
    const area = screen.getByRole('region', { name: '指标趋势结果' });
    expect(within(area).getByText('按合同金额合计')).toBeVisible();
    expect(within(area).getByText('实到扣退款')).toBeVisible();
    expect(within(area).getByText('signed_date')).toBeVisible();
    expect(within(area).getByText('payment_date')).toBeVisible();
  });

  it('候选定义显示名相同时仍能看见编号与聚合规则差异', async () => {
    render(<MetricVersionDiff version={{
      candidate: 'new_total', definition: '净回款', expression: 'sum(payment_amount,payment_date)',
      previous_candidate: 'old_total', old_definition: '净回款', previous_expression: 'sum_positive(payment_amount,payment_date)',
    }} />);
    const diff = screen.getByRole('region', { name: '变更对比' });
    await waitFor(() => {
      expect(diff).toHaveTextContent('old_total');
      expect(diff).toHaveTextContent('new_total');
      expect(diff).toHaveTextContent('sum_positive(payment_amount,payment_date)');
      expect(diff).toHaveTextContent('sum(payment_amount,payment_date)');
    });
  });
});
