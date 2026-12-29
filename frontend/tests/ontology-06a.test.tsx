import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App } from 'antd';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { FormsPage } from '../src/features/ontology/open/FormsPage';
import { MetricSeries } from '../src/features/ontology/open/MetricSeries';
import { MetricVersionDiff } from '../src/features/ontology/open/MetricVersionDiff';
import type { Api } from '../src/lib/api';

describe('AC-02 开放本体', () => {
  it('轻表单仅渲染对象配置字段，并提交当前对象版本', async () => {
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
      return { id: 21 };
    });
    const api: Api = async <T,>(path: string, options?: Parameters<Api>[1]) => await response(path, options) as T;
    const user = userEvent.setup();
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <App><FormsPage api={api} hasWorkspace canSubmit /></App>
    </QueryClientProvider>);
    await user.click(await screen.findByRole('button', { name: '填写' }));
    const drawer = await screen.findByRole('dialog');
    expect(within(drawer).queryByLabelText('审批结果')).toBeNull();
    await user.type(within(drawer).getByLabelText('维修单'), 'M-007');
    await user.type(within(drawer).getByLabelText('数值工时'), '3.01');
    await user.click(within(drawer).getByRole('button', { name: '提交补录' }));
    expect(response).toHaveBeenCalledWith('/ontology/forms/7/entries', {
      method: 'POST', body: { object_version: 3, values: { ticket: 'M-007', hours: '3.01' } },
    });
  });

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
