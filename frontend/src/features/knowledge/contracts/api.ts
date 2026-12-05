import { documentPath } from '../library/api';

export type RecordId = string | number;
export type ContractLink = { status: 'LINKED' | 'NEEDS_REVIEW'; record_id: RecordId | null; contract_no?: string };
export type ContractDocument = { id: number; filename: string; preview_url?: string | null };
export type ContractRecord = {
  id: RecordId;
  contract_no: string;
  customer_name: string | null;
  source_batch_id: string | number;
  source_record_no: string | null;
  source_row_no?: number | null;
  documents: ContractDocument[];
};

export const contractLinkPath = (documentId: number) => `${documentPath(documentId)}/contract-link`;
export const contractQuery = (contractNo: string) => new URLSearchParams({ contract_no: contractNo }).toString();
export const contractRecordsPath = (contractNo: string) => `/knowledge/contracts?${contractQuery(contractNo)}`;
