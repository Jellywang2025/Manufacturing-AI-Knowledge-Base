import { documentPath } from '../library/api';

export type RecordId = string | number;
export type ContractLink = { status: 'LINKED' | 'NEEDS_REVIEW'; record_id: RecordId | null; contract_no?: string | null };
export type ContractDocument = { id: number; filename: string; preview_url?: string | null };
export type ContractEvidenceBinding = { evidence_id: number; binding: string };
export type ContractAnalysisReceipt = {
  mapping_version_id: number;
  references: {
    document_id: number; record_id: string; document_version: string;
    evidence_bindings?: ContractEvidenceBinding[];
  }[];
};
export type ContractRecord = {
  id: RecordId;
  contract_no: string;
  customer_name: string | null;
  source_batch_id: string | number;
  source_record_no: string | null;
  source_row_no?: number | null;
  signed_date?: string | null;
  signed_business_date?: string | null;
  contract_amount?: string | null;
  documents: ContractDocument[];
  analysis_receipt?: ContractAnalysisReceipt;
};

export const contractLinkPath = (documentId: number) => `${documentPath(documentId)}/contract-link`;
export function contractQuery(contractNo: string, recordId?: RecordId) {
  const query = new URLSearchParams({ contract_no: contractNo });
  if (recordId !== undefined) query.set('record_id', String(recordId));
  return query.toString();
}
export const contractRecordsPath = (contractNo: string) => `/knowledge/contracts?${contractQuery(contractNo)}`;
export const contractAnalysisReceiptPath = (contractNo: string, recordId: RecordId) =>
  `/knowledge/contracts?${contractQuery(contractNo, recordId)}&analysis_receipt=true`;
