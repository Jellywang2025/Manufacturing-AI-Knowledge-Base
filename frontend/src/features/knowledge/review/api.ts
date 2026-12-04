export type SourceLine = {
  page_no: number;
  text: string;
  bbox: [number, number, number, number];
  confidence?: number;
};

export type ReviewItem = {
  id: number;
  document_id: number;
  filename: string;
  field: string;
  label: string;
  kind: 'SAMPLE' | 'PENDING';
  status: 'PENDING' | 'READY' | 'CONFIRMED';
  reason: string;
  value: string | null;
  evidence: SourceLine[];
  context: SourceLine[];
  dependencies?: string[];
  continuation_confirmed?: boolean;
  goods_owner?: string | null;
  revision?: number;
  can_review?: boolean;
  requires_source?: boolean;
};

export type Decision = {
  item_id: number;
  action: 'CONFIRM' | 'CORRECT' | 'KEEP_PENDING';
  value?: string;
  continuation_confirmed?: boolean;
  goods_owner?: string | null;
  revision?: number;
  source?: SourceLine;
};

export type CalibrationEntry = {
  id: number;
  field: string;
  label: string;
  operation_id: string;
  actor_kind: 'HUMAN' | 'SYSTEM';
  actor_id: number | null;
  actor_name: string | null;
  old_value: string | null;
  new_value: string | null;
  old_status?: ReviewItem['status'] | null;
  new_status?: ReviewItem['status'] | null;
  old_continuation_confirmed?: boolean | null;
  new_continuation_confirmed?: boolean | null;
  old_goods_owner?: string | null;
  new_goods_owner?: string | null;
  old_evidence_id?: number | null;
  new_evidence_id?: number | null;
  created_at: string;
};

export type Evidence = {
  id: number;
  label: string;
  value: string;
  evidence: SourceLine[];
};

export type EvidenceReference = Evidence & { corrected: boolean; replacement: Evidence | null; eligible_for_formal?: boolean };
