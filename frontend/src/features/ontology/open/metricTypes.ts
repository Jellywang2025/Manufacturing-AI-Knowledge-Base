export type Candidate = { code: string; label: string; expression: string };
export type MetricSpec = {
  code: string; version: number; label: string; object_code: string; unit: string; candidates: Candidate[];
  dimensions: string[]; tax_basis: 'not_applicable' | 'tax_inclusive' | 'tax_exclusive';
  deduplicate_by: string[]; evidence_fields: string[]; missing_value: 'unavailable' | 'reject';
};
export type MetricVersion = {
  id: number; version: number; candidate: string; definition: string; old_definition: string | null;
  expression: string; previous_candidate: string | null; previous_expression: string | null;
  effective_on: string; confirmed_by_name: string; confirmed_at: string;
};
export type MetricCard = {
  id: number; name: string; active: boolean; owner_user_id: number; spec: MetricSpec;
  status: 'pending' | 'confirmed' | 'inactive';
  positions: { department_id: number; department_name: string; candidate: string }[];
  latest: MetricVersion | null; effective: MetricVersion | null;
};
export type MetricSeries = {
  card_id: number; name: string; unit: string; candidate: string; definition: string; date_field: string;
  date_field_label?: string;
  start_on: string; end_on: string; data_cutoff: string | null; effective_on: string | null; version: number | null;
  missing_rows: number; points: { date: string; value: string | null; evidence_count: number }[];
  sources: { batch_id: number; source_system: string; filename?: string; sheet_name?: string }[];
};
export type MetricSnapshot = {
  id: number; version_id: number; business_date: string; created_at: string; mode: 'published' | 'recalculated';
  result: MetricSeries;
};
