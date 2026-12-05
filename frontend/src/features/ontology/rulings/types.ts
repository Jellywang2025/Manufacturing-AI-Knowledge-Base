import type { Profile } from '../../system/types';

export const rulingsPath = '/ontology/rulings';
const readPermission = 'ontology:ruling:read';
export const createPermission = 'ontology:ruling:create';
export const confirmPermission = 'ontology:ruling:confirm';

export function canReadRulings(user: Profile) {
  return user.is_fde_admin || (user.data_scope === 'ALL' && user.permissions.includes(readPermission));
}

export function canChangeRulings(user: Profile, permission: string) {
  return user.is_fde_admin || user.permissions.includes(permission);
}

export const methods = {
  shipped_quantity: '按发货算',
  signed_quantity: '按签收算',
};
export type Method = keyof typeof methods;

export type Owner = { user_id: number; username: string };
export type Source = {
  batch_id: number;
  mapping_version_id: number;
  source_system: string;
  filename: string | null;
  sheet_name: string | null;
  created_at: string;
};
export type CreationOptions = {
  owners: Owner[];
  departments: { id: number; name: string }[];
  sources: Source[];
};
export type Card = { id: number; name: string; owner: Owner };
export type CardDetails = Card & {
  provenance: Source & { raw_doc_nos: string[] };
  comparison: {
    method: Method;
    department_name: string;
    definition: string;
    value: number | string;
    unit: string;
  }[];
};
type Confirmation = {
  effective_on: string;
  confirmed_by: number;
  confirmed_by_name: string;
  confirmed_at: string;
};
export type Version = Confirmation & { id: number; version: number; method: Method; definition: string };
export type Snapshot = {
  id: number;
  version_id: number;
  business_date: string;
  definition: string;
  value: string | number;
  unit: string;
  mode: 'published' | 'recalculated';
};
export type MethodLog = Confirmation & { field: 'method'; old_value: string | null; new_value: string };

const displayTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, timeZoneName: 'short',
});

export function timeLabel(timestamp: string) {
  return displayTime.format(new Date(timestamp));
}
