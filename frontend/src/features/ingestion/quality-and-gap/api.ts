import { ingestionPath, type IngestionTransfer } from '../extract-and-load/api';

export const quality = `${ingestionPath}/quality`;
export const gaps = `${ingestionPath}/data-gaps`;
export type FileFormat = 'csv' | 'xlsx';

export type Dimension = {
  code: string; name: string; pass_rate: number; total_count: number; issue_count: number;
};
export type QualityIssue = {
  id: number; dimension: string; table_name: string; raw_doc_no: string;
  field_name: string; issue_type: string; plain_summary: string;
};
export type QualityRun = {
  id: number; workspace_id: number; overall_score: number; alignment_rate: number;
  dimensions: Dimension[]; issues: QualityIssue[]; created_at: string;
};
export type Reconciliation = {
  id: number; run_id: number; table_name: string; raw_doc_no: string; issue_type: string;
  question: string; options: string[]; status: 'PENDING' | 'CONFIRMED';
  selected_option: string | null; business_note: string | null;
};

export const gapTypes = {
  missing_receipt_date: '缺少客户签收日期',
  missing_production_allocation: '缺少合产分货记录',
  custom: '其他数据缺口',
};
export const gapStatuses = { OPEN: '待处理', IN_PROGRESS: '处理中', RESOLVED: '已解决' };
export type GapType = keyof typeof gapTypes;
export type GapStatus = keyof typeof gapStatuses;
export type GapInput = {
  title: string; gap_type: GapType; affected_scope: string; degradation_strategy: string; owner_name: string;
};
export type DataGap = GapInput & {
  id: number; status: GapStatus; supplement_row_count: number; supplement_table: string | null;
};

const tables: Record<string, string> = {
  raw_customers: '客户台账', raw_contracts: '销售合同', raw_opportunities: 'CRM 商机',
  raw_sales_orders: '销售订单', raw_work_orders: '生产工单', raw_production_allocations: '合产分配记录',
  raw_shipments: '发货与签收', raw_invoices: '开票台账', raw_payments: '回款台账',
};
export const tableName = (key: string) => tables[key] ?? key;

const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
export const countText = (value: number) => number.format(value);
export const percent = (value: number) => `${number.format(value)}%`;

export async function download(transfer: IngestionTransfer, path: string, name: string) {
  const response = await transfer(path);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
