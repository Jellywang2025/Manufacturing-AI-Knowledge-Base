import type { ContractEvidenceBinding } from '../../knowledge/contracts/api';

export const playbookRead = 'analytics:playbook:read';
export const receivablesRead = 'analytics:metric:receivables';
export const scenes = {
  fulfillment: '产销履约与延期风险排查',
  receivables: '合同执行与逾期回款归因',
} as const;
export type Scene = keyof typeof scenes;
export type RawEvidence = {
  kind: 'raw'; raw_doc_no: string; business_no: string; source_system: string; label: string; batch_id: number;
  observed_date?: string | null; observed_quantity?: string | null; observed_amount?: string | null;
  observed_repetitions?: number;
  fact_row_index?: number | null;
  review_reason?: string | null;
};
export type DocumentEvidence = {
  kind: 'document'; document_id: number; evidence_id: number; filename: string; document_version: string;
  contract_no: string; label: string; page_no: number; bbox: [number, number, number, number]; text: string;
};
export type SettlementEvidence = {
  kind: 'settlement'; revision_id: number; record_id: string; contract_no: string;
  version: number; username: string; created_at: string; explanation: string;
};
export type Evidence = RawEvidence | DocumentEvidence | SettlementEvidence;
export type ChartData = {
  title: string; unit: string; categories: string[]; series: { name: string; data: (string | null)[] }[];
};
export type Snapshot = {
  scene: Scene; business_date: string; generated_at: string; data_updated_at: string | null;
  mapping_version_id: number | null; ruling_version_id: number | null; ruling_method: string | null;
  batch_ids: number[]; source_systems: string[]; metrics: Record<string, string | null>;
  framework_execution?: {
    unit: 'ratio'; rate: string | null; agreed_quantity: string | null;
    delivered_quantity: string | null; reasons: string[];
  } | null;
  metric_definitions: Record<string, string>;
  rows: { number: string; category: string; facts: Record<string, string> }[];
  checks: { label: string; passed: boolean; detail: string }[];
  chart: ChartData; trend: ChartData; warnings: string[]; limitations: string[];
  narrative: string; evidence_notice: string | null; evidence: Evidence[];
  attribution?: { row_index: number; reason: string; evidence_indices: number[] } | null;
};
export type AnalysisRun = Snapshot & { analysis_id: number; contract_evidence_basis?: ContractEvidenceBinding[] };

export function todayInChina() {
  const parts = new Intl.DateTimeFormat('en', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts();
  return ['year', 'month', 'day'].map((type) => parts.find((part) => part.type === type)?.value).join('-');
}

export function displayTime(value: string) {
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short',
  }).format(new Date(value));
}
