export type Capability = 'Reconcilable' | 'Supplementable' | 'RulableMetric' | 'EvidenceLinkable' | 'CommitmentTrackable';
export const capabilityLabels: Record<Capability, string> = {
  Reconcilable: '可核对', Supplementable: '可补录', RulableMetric: '可裁决指标',
  EvidenceLinkable: '可挂接原文', CommitmentTrackable: '可追踪承诺',
};
export type Attribute = {
  code: string; name: string; kind: 'text' | 'number' | 'date' | 'enum'; required: boolean; options: string[];
};
export type Relation = { code: string; name: string; target: string };
export type ObjectDefinition = {
  name: string; fields: Attribute[]; relations: Relation[]; capabilities: Capability[]; form_fields: string[];
  owner_user_id?: number | null; department_id?: number | null; active: boolean;
};
export type ObjectView = ObjectDefinition & { id: number; code: string; version: number; built_in: false };
export type BuiltinObject = Omit<ObjectDefinition, 'fields'> & {
  code: string; built_in: true; fields: Pick<Attribute, 'code' | 'name'>[];
};
export type GraphObject = ObjectView | BuiltinObject;
export type ObjectGraph = { objects: GraphObject[]; capabilities: Capability[] };
export type ObjectVersion = { id: number; version: number; created_at: string; definition: ObjectDefinition };
export type Entry = {
  id: number; object_id: number; object_version: number; actor_id: number; created_at: string;
  values: Record<string, string | null>; field_labels?: Record<string, string>;
};
