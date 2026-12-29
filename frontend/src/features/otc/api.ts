export const deliveryRead = 'otc:commitment:read';
export const deliveryWrite = 'otc:commitment:write';
export const claimRead = 'otc:claim:read';
export const claimWrite = 'otc:claim:write';
export const deliveriesPath = '/otc/commitments';
export const receiptsPath = '/otc/bank-receipts';

export const deliveryDates = [
  ['supplier_confirmed_date', '供应商确认交期'],
  ['factory_expected_completion_date', '工厂预计完工日'],
  ['logistics_in_transit_date', '物流在途日'],
  ['customer_promised_receipt_date', '客户收货承诺日'],
] as const;

export const relationships = {
  signing_customer: '签约客户',
  affiliated_company: '关联公司代付',
  other_third_party: '其他第三方代付',
};

type Payer = { name: string; relationship: keyof typeof relationships };
type Origin = { batch_id: number; raw_doc_no: string };
export type ContractChoice = {
  contract_id: string;
  contract_no: string;
  customer_name: string | null;
  receivable_amount?: string;
};
export type OrderChoice = { number: string; planned_quantity: string | null };
export type DeliveryRow = Record<(typeof deliveryDates)[number][0], string | null> & {
  id: number;
  contract_id: string;
  contract_no: string;
  sales_order_no: string;
  signing_customer_name: string;
  priority?: boolean | null;
  payer: Payer;
  status: 'active' | 'disabled';
  negotiated?: boolean;
};
export type Contact = { id: number; name: string; effective_from: string; effective_to: string | null };
export type Segment = {
  segment_no: string;
  planned_quantity: number;
  shipped_quantity: number;
  pending_quantity: number;
  signed_quantity: number;
  completed_on: string | null;
  evidence_reference: string | null;
};
export type DeliveryDetail = DeliveryRow & {
  is_breached: boolean;
  contacts: Contact[];
  segments: Segment[];
  reschedules: {
    id: number;
    old_customer_promised_receipt_date: string;
    new_customer_promised_receipt_date: string;
    evidence_reference: string;
  }[];
  source: Origin;
  order_source: Origin;
};
export type Receipt = {
  id: number;
  bank_transaction_no: string;
  received_on: string;
  received_amount: string;
  claimed_amount: string;
  unallocated_amount: string;
  status: 'unclaimed' | 'claimed' | 'disabled';
  payer_name: string;
  payer_relationship: keyof typeof relationships;
  evidence_reference: string;
  original_evidence_reference: string;
};
export type Claim = {
  id: number;
  receipt_id: number;
  evidence_reference: string;
  allocations: { contract_id: string; contract_no: string; amount: string; source_record_no: string }[];
};

export function yuan(value: string) {
  const [whole, fraction] = value.split('.');
  return `¥${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}.${(fraction ?? '').padEnd(2, '0')}`;
}
