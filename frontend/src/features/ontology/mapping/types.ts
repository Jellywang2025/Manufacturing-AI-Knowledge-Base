import type { Profile } from '../../system/types';

export type PathCode = 'direct' | 'framework' | 'make_to_order' | 'merged';
export type BindingKind = 'main' | 'detail' | 'bridge';
export type FieldTemplate = { code: string; name: string };
export type BusinessObject = FieldTemplate & {
  fields?: FieldTemplate[]; kind?: BindingKind; supports_detail?: boolean;
};
export type Template = { paths: { code: PathCode; name: string }[]; objects: BusinessObject[] };
export type Batch = {
  batch_id: number; filename: string | null; sheet_name: string | null; source_system?: string;
};
export type Source = { table_name: string; columns: string[]; batches?: Batch[]; excel_sources: Batch[] };
export type SourceRef = { table_name: string; batch_id?: number; sheet_name?: string };
export type Binding = {
  object: string; kind: BindingKind; source: SourceRef; fields: Record<string, string>; declared_path?: PathCode;
};
export type Join = {
  from_table: string; from_column: string; to_table: string; to_column: string;
  path?: Exclude<PathCode, 'direct'> | null;
};
export type JoinPath = NonNullable<Join['path']>;
export type Draft = {
  enabled_paths: PathCode[];
  bindings: Binding[];
  joins: Join[];
  path_values?: Partial<Record<PathCode, string>>;
};
export type VersionSummary = { id: number; created_at: string; created_by: number };
export type Version = VersionSummary & { draft: Draft; yaml: string };
export type Validation = {
  valid: boolean;
  coverage: { mapped: number; required: number };
  issues: { message: string }[];
  yaml: string;
  allocation_count: number;
  allocation_page: number;
  allocation_page_size: number;
  allocation_preview: {
    work_order_no: string; completed_quantity: number | string; unallocated_quantity: number | string;
    unallocated_label: string;
    allocations: { sales_order_no: string; allocated_quantity: number | string }[];
  }[];
};

export const endpoints = '/ontology/mappings';
export const activatePermission = 'ontology:mapping:activate';
export function canReadMapping(profile: Profile) {
  return profile.is_fde_admin
    || (profile.data_scope === 'ALL' && profile.permissions.includes('ontology:mapping:read'));
}
export const emptyDraft: Draft = { enabled_paths: [], bindings: [], joins: [] };
export const bindingLabels = { main: '主表', detail: '从表', bridge: '桥表' };
export const joinId = (join: Join) => JSON.stringify([
  join.from_table, join.from_column, join.to_table, join.to_column, join.path ?? null,
]);
export const sameJoinPort = (join: Join) =>
  join.from_table === join.to_table && join.from_column === join.to_column;

const pathJoins = [
  ['framework', 'sales_orders', 'opportunity_no', 'opportunities', 'opportunity_no'],
  ['make_to_order', 'work_orders', 'sales_order_no', 'sales_orders', 'sales_order_no'],
  ['merged', 'production_allocations', 'work_order_no', 'work_orders', 'work_order_no'],
  ['merged', 'production_allocations', 'sales_order_no', 'sales_orders', 'sales_order_no'],
] as const;

export function standardEndpoints(join: Join, bindings: Binding[]) {
  return pathJoins.flatMap(([path, child, foreignKey, parent, primaryKey]) => {
    const from = bindings.find((binding) => binding.object === child && binding.kind !== 'detail');
    const to = bindings.find((binding) => binding.object === parent && binding.kind !== 'detail');
    if (from?.source.table_name !== join.from_table || to?.source.table_name !== join.to_table) return [];
    return [{ path,
      from: { source: from.source, column: from.fields[foreignKey] },
      to: { source: to.source, column: to.fields[primaryKey] },
    }];
  });
}

export function standardJoinPaths(
  join: Join, bindings: Binding[], hasColumn: (source: SourceRef, column: string) => boolean,
): JoinPath[] {
  return [...new Set(standardEndpoints(join, bindings).filter(({ from, to }) =>
    from.column === join.from_column && to.column === join.to_column
    && hasColumn(from.source, from.column) && hasColumn(to.source, to.column)).map(({ path }) => path))];
}

export function isStandardEndpoint(binding: Binding, column: string) {
  return binding.kind !== 'detail' && pathJoins.some(([, child, foreignKey, parent, primaryKey]) =>
    (binding.object === child && binding.fields[foreignKey] === column)
    || (binding.object === parent && binding.fields[primaryKey] === column));
}

export function batchLabel(batch: Batch) {
  return [batch.filename ?? batch.source_system, batch.sheet_name, `批次 ${batch.batch_id}`]
    .filter(Boolean).join(' / ');
}

export function fileBatches(source: Source) {
  return (source.batches ?? source.excel_sources).filter((batch) => /\.(xlsx|csv)$/i.test(batch.filename ?? ''));
}
