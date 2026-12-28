export type Workspace = { id: number; code: string; name: string };
export type Profile = {
  workspace_id: number | null; user_id: number; username: string; is_fde_admin: boolean;
  role_ids: number[]; role_names?: string[]; dept_id: number | null; dept_descendants: number[]; permissions: string[];
  data_scope?: DataScope;
};
type Lifecycle = { is_active?: boolean; disabled_at?: string | null; deleted_at?: string | null };
export type Department = Lifecycle & { id: number; name: string; parent_id: number | null; ancestors: string };
export const dataScopes = {
  ALL: '全公司', CUSTOM_DEPT: '指定部门', DEPT_AND_CHILD: '本部门及下级', DEPT_ONLY: '仅本部门', SELF_ONLY: '仅本人负责',
};
export type DataScope = keyof typeof dataScopes;
export type Role = Workspace & Lifecycle & { data_scope: DataScope; custom_dept_ids: number[]; permissions: string[] };
export type Permission = { code: string; name: string };
export type Employee = Lifecycle & {
  id: number; username: string; display_name?: string | null; dept_id: number | null;
  role_ids: number[]; role_names?: string[]; data_scopes?: DataScope[];
};
export type McpToken = {
  id: number; name: string; token_mask: string; bound_user_id: number | null; bound_role_id: number | null;
  expires_at: string; revoked_at: string | null;
};
export type AuditLog = { id: number; user_id: number | null; action: string; resource_id: number | null; created_at: string };
export type ModelSettings = { base_url: string; model_name: string; api_key_masked: string; source: 'environment' | 'workspace' };
