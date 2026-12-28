import { ApiError, scopedSignal } from '../../../lib/api';

export const ingestionPath = '/ingestion';

export type Role = 'sales' | 'production' | 'warehouse' | 'finance';
export const roles: Record<Role, string> = { sales: '销售', production: '生产', warehouse: '仓库', finance: '财务' };

export type Cde = {
  role: Role; table_code: string; table_name: string; plain_guide: string; masking_boundary: string;
  required_fields: { field_code: string; field_name: string }[];
  sample_rows: Record<string, string | number | null>[];
};

export type DbType = 'postgresql' | 'sqlite' | 'mssql' | 'mysql' | 'oracle' | 'feishu_bitable';
export const dbNames: Record<DbType, string> = {
  postgresql: 'PostgreSQL', sqlite: 'SQLite', mssql: 'SQL Server', mysql: 'MySQL', oracle: 'Oracle', feishu_bitable: '飞书多维表格',
};

export type BitableConfig = { modified_field: string; fingerprint_field: string; source_fingerprint: string };

export type Source = {
  datasource_id: number; source_system: string; name: string; db_type: DbType; password_masked?: string;
  connector_config?: BitableConfig | null;
};
export type UploadPreview = { sheets: { sheet_name: string | null; columns: string[] }[] };

export type Batch = {
  batch_id: number; source_system: string; target_table: string; row_count: number; status: string;
  storage_key: string | null; filename: string | null; sheet_name: string | null; datasource_id: number | null;
  created_at: string;
};

export type IngestionTransfer = (path: string, form?: FormData, request?: AbortSignal) => Promise<Response>;

export function createIngestionTransfer(token: string, workspace: number, logout: () => void, scope?: AbortSignal): IngestionTransfer {
  return async (path, form, request) => {
    const signal = scopedSignal(scope, request);
    signal?.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}`, 'X-Workspace-Id': String(workspace) });
    const response = await fetch(`/api/v1${ingestionPath}${path}`, { headers, signal, method: form ? 'POST' : 'GET', body: form,
      cache: 'no-store', redirect: 'error' });
    signal?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401) logout();
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '请求失败，请稍后重试');
    }
    return response;
  };
}

export function formText(form: FormData, key: string) {
  return String(form.get(key) ?? '').trim();
}

export function landedMessage(batch: Batch) {
  return `批次 ${batch.batch_id} 已落仓 ${batch.row_count.toLocaleString('zh-CN')} 行`;
}
