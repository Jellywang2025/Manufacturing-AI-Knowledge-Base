export type Basis = 'contract' | 'invoice' | 'received';
export const basisNames: Record<Basis, string> = { contract: '签约收入', invoice: '开票收入', received: '实收收入' };

export type Policy = { version: number; basis: Basis; include_expedite: boolean; redline: string };
export type Evidence = { source: string; record_id: string; field: string; batch?: number; reference?: string };
export type Row = {
  order_no: string; status: 'valid' | 'missing_basis'; fact_version: string; policy_version: number;
  basis: Basis; include_expedite: boolean; revenue: string | null; cost: string | null;
  expedite: string; freight: string; discount: string; margin: string | null; margin_rate: string | null;
  reasons: string[]; evidence: Evidence[]; proposal_id: number | null;
};
export type Page<RowType> = { items: RowType[]; total: number; limit: number; offset: number };
export type Result = Page<Row> & {
  valid_count: number; missing_count: number; margin: string | null; margin_rate: string | null;
  breakdown: { code: string; label: string; value: string | null }[]; policy_version: number;
};
export type Change = {
  id: number; order_no?: string; status: string; actor_id: number | null; created_at: string;
  before: Record<string, unknown> | null; after: Record<string, unknown>;
};
export const marginPath = '/margin';
export const orderPath = (number: string) => marginPath + '/orders/' + encodeURIComponent(number);
const decimal = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
export const amount = (value: string | null | undefined) => value == null ? '—' : decimal.format(Number(value));
export const rate = (value: string | null | undefined) => value == null ? '—' : percent.format(Number(value));
