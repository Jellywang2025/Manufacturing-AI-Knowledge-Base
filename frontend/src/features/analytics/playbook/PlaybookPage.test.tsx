import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { ApiError, type Api } from '../../../lib/api';
import { BrowserSearchProvider } from '../../../lib/use-optional-search';
import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { PlaybookPage } from './PlaybookPage';
import type { AnalysisRun } from './api';

const emptyChart = { title: '核对趋势', unit: '件', categories: [], series: [] };
const result: AnalysisRun = {
  analysis_id: 17, scene: 'fulfillment', business_date: '2026-12-10',
  generated_at: '2026-12-11T00:00:00Z', data_updated_at: null, mapping_version_id: 1,
  ruling_version_id: 2, ruling_method: 'signed_quantity', batch_ids: [], source_systems: [],
  metrics: {}, metric_definitions: {}, checks: [], chart: emptyChart, trend: emptyChart,
  warnings: [], limitations: [], narrative: '本次场景包含两条订单。',
  evidence_notice: null, attribution: { row_index: 0, reason: '服务端默认归因', evidence_indices: [0] },
  rows: [
    { number: '0007', category: '已确认延期', facts: { '待发量': '30' } },
    { number: '0007+&', category: '缺签收凭据', facts: { '待发量': '9' } },
  ],
  evidence: [
    { kind: 'raw', label: '销售订单', raw_doc_no: 'FIRST', business_no: '0007', batch_id: 1, source_system: 'ERP', fact_row_index: 0 },
    { kind: 'raw', label: '销售订单', raw_doc_no: 'TARGET', business_no: '0007+&', batch_id: 1, source_system: 'ERP', fact_row_index: 1 },
  ],
};

function open(run: AnalysisRun | ApiError, target: string, contract = false) {
  const api = vi.fn();
  if (run instanceof ApiError) api.mockRejectedValueOnce(run);
  else api.mockResolvedValueOnce(run).mockResolvedValueOnce({ id: 208 });
  const query = new URLSearchParams({ [contract ? 'contract_no' : 'sales_order_no']: target });
  render(<MemoryRouter initialEntries={['/analysis/otc?' + query]}><BrowserSearchProvider><WorkbenchTheme>
    <PlaybookPage api={api as Api} transfer={{} as LibraryTransfer} available canRead canReadReceivables canSave
      configure={{ ruling: { to: '/data/metrics', label: '配置指标口径裁决' } }} />
  </WorkbenchTheme></BrowserSearchProvider></MemoryRouter>);
  return api;
}

test('精确定位订单事实与该行依据，保存后带真实报告 ID', async () => {
  const api = open(result, '0007+&');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选订单 0007+&' }));
  expect(target.getByText('9')).toBeVisible();
  expect(target.queryByText('服务端默认归因')).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: /TARGET/ }));
  const evidence = within(await screen.findByRole('dialog', { name: '原始依据' }));
  expect(evidence.getByText('TARGET')).toBeVisible();
  expect(evidence.queryByText('FIRST')).not.toBeInTheDocument();
  await user.click(evidence.getByRole('button', { name: '关闭依据' }));
  await user.click(screen.getByRole('button', { name: '保存报告' }));
  const form = within(await screen.findByRole('dialog', { name: '保存分析报告' }));
  await user.type(form.getByRole('textbox', { name: '报告名称' }), '跟进 0007+&');
  await user.click(form.getByRole('button', { name: '保存' }));
  expect(await screen.findByRole('link', { name: '前往报告库查看/分享' })).toHaveAttribute('href', '/analysis/reports?report_id=208');
  expect(api).toHaveBeenNthCalledWith(2, '/analysis/reports', expect.objectContaining({
    body: { analysis_id: 17, title: '跟进 0007+&' },
  }));
});

test('合同深链运行回款场景，按编号定位有权的合同事实和人工说明', async () => {
  const receivables: AnalysisRun = {
    ...result, scene: 'receivables', attribution: null,
    rows: [{ number: '0005+&', category: '资料不足·待补依据', facts: { '未收金额': '175.01' } }],
    evidence: [{ kind: 'settlement', revision_id: 58, record_id: 'opaque-record', contract_no: '0005+&',
      version: 1, username: '财务专员', created_at: result.generated_at, explanation: '已按原始回单核对金额。' }],
  };
  const api = open(receivables, '0005+&', true);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  expect(api).toHaveBeenCalledWith('/analysis/otc/runs', expect.objectContaining({
    body: { scene: 'receivables', business_date: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) },
  }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('175.01')).toBeVisible();
  await user.click(target.getByRole('button', { name: '人工补录说明' }));
  const evidence = within(await screen.findByRole('dialog', { name: '原始依据' }));
  expect(evidence.getByText('已按原始回单核对金额。')).toBeVisible();
});

test('业务日没有已确认口径时提供对应配置页入口', async () => {
  open(new ApiError(409, '所选业务日没有生效指标口径，请先确认口径'), '0007+&');
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(await screen.findByRole('link', { name: '配置指标口径裁决' })).toHaveAttribute('href', '/data/metrics');
  expect(screen.queryByRole('region', { name: '所选订单 0007+&' })).not.toBeInTheDocument();
});

test('同号多行时提示并由用户明确选择，各条依据归属独立', async () => {
  const repeated: AnalysisRun = { ...result, rows: [...result.rows, {
    number: '0007+&', category: '发收有差异', facts: { '待发量': '111' },
  }] };
  open(repeated, '0007+&');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选订单 0007+&' }));
  expect(target.getByText(/同号.*多条/)).toBeVisible();
  expect(target.queryByRole('button', { name: /TARGET/ })).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: /发收有差异/ }));
  expect(target.getByText('111')).toBeVisible();
  expect(target.getByText(/暂无可定位依据/)).toBeVisible();
});
