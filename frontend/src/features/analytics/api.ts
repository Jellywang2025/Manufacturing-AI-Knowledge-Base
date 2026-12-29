import { scopedSignal, ApiError, type Api } from '../../lib/api';

export const overviewPath = '/analysis/overview';
export const readOverview = 'analytics:overview:read';
export const configureOverview = 'analytics:overview:configure';
export const supplementOverview = 'analytics:settlement:supplement';

export type Priority = 'order_first' | 'receivables_first';
export type Amount = string | number;
export type OrderLabel = '已确认延期' | '临期未发齐' | '发收有差异' | '缺签收凭据';
export type ReceivableStatus = '已确认逾期' | '即将到期' | '资料不足·待补依据' | '已结清';
export type MissingItem = 'payment_term' | 'amount_conflict' | 'trigger_date' | 'receivable_amount' | 'payment_amount' | 'contract_signed_date';

export type Order = {
  sales_order_no: string;
  promised_date: string | null;
  order_quantity: Amount | null;
  unshipped_quantity: Amount | null;
  labels: OrderLabel[];
  shipments: {
    shipment_no: string; shipped_quantity: Amount | null; signed_quantity: Amount | null;
    difference_quantity: Amount | null; shipped_date: string | null; signed_date: string | null;
  }[];
  reference_letters?: { reference_no: string; label: string; proposed_date: string | null }[];
  review_sources?: {
    batch_id: number; raw_doc_no: string; promised_date: string | null; order_quantity: Amount | null;
  }[];
  review_shipment_nos?: string[];
};

export type WorkOrder = {
  work_order_no: string;
  completed_quantity: Amount;
  unallocated_quantity: Amount;
  unallocated_label: string | null;
  allocations: { sales_order_no: string; allocated_quantity: Amount }[];
  review_order_nos?: string[];
};

export type SupplementSource = { label: string; username: string; created_at: string; user_id: number };
export type Receivable = {
  id: string;
  contract_no: string;
  status: ReceivableStatus | null;
  due_date: string | null;
  payment_node: string | null;
  trigger_date: string | null;
  missing_items: MissingItem[];
  paid_amount: Amount | null;
  outstanding_amount: Amount | null;
  prepayment_status: string | null;
  can_supplement: boolean;
  source: SupplementSource | null;
};

export type Overview = {
  priority: Priority;
  warning_days: number;
  mapping_version_id: number | null;
  ruling_version_id: number | null;
  orders: Order[];
  work_orders: WorkOrder[];
  receivables: Receivable[];
  monitored_receivables?: Receivable[];
  target_receivable?: Receivable;
  kpis?: {
    confirmed_delayed_order_count: number;
    confirmed_overdue_amount: Amount | null;
    insufficient_evidence_amount: Amount | null;
    unallocated_production_quantity: Amount;
  };
};

export type SupplementInput = {
  base_version?: number;
  due_date?: string;
  trigger_date?: string;
  payment_node?: string;
  confirmed_amount?: string;
  explanation: string;
  attachment_ids?: number[];
};
export type SupplementAttachment = { id: number; filename: string };
export type SupplementRevision = SupplementSource & SupplementInput & {
  id: number; version: number; attachments: SupplementAttachment[];
};

export const supplementPath = (id: string) => `${overviewPath}/receivables/${encodeURIComponent(id)}/supplement`;

export function createAnalyticsApi(api: Api, token: string, workspaceId: number | null, expired: () => void, scope?: AbortSignal) {
  async function transfer(path: string, signal: AbortSignal, body?: FormData) {
    signal = scopedSignal(scope, signal);
    signal.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}` });
    if (workspaceId != null) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${path}`, {
      method: body ? 'POST' : 'GET', headers, body, signal, cache: 'no-store', redirect: 'error',
    });
    if (!response.ok) {
      if (response.status === 401 && !signal.aborted) expired();
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '附件操作失败，请重试');
    }
    return response;
  }
  return {
    async save(id: string, basis: SupplementInput, files: File[], signal: AbortSignal) {
      if (files.length === 0) {
        await api(supplementPath(id), { method: 'PUT', body: basis, signal });
        return;
      }
      const form = new FormData();
      form.set('basis', JSON.stringify(basis));
      for (const file of files) form.append('attachments', file);
      await transfer(supplementPath(id), signal, form);
    },
    async download(id: string, attachment: SupplementAttachment, signal: AbortSignal) {
      const response = await transfer(`${supplementPath(id)}/attachments/${attachment.id}`, signal);
      const blob = await response.blob();
      signal.throwIfAborted();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = attachment.filename;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  };
}

export type AnalyticsApi = ReturnType<typeof createAnalyticsApi>;
