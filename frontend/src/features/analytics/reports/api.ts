import { ApiError } from '../../../lib/api';
import type { Scene, Snapshot } from '../playbook/api';
import type { ExportFormat } from './DocumentExport';
import { saveExport } from './saveExport';

export const reportRead = 'analytics:report:read';
export const reportsPath = '/analysis/reports';
export type Report = {
  id: number; title: string; scene: Scene; generated_at: string; saved_at: string; can_share: boolean;
};
export type SavedReport = Report & { snapshot: Snapshot | null; data_notice?: string | null };
export type ShareOptions = {
  users: { id: number; name: string }[];
  departments: { id: number; name: string }[];
};

export function createReportDownload(token: string, workspaceId: number | null, logout: () => void, scope?: AbortSignal) {
  return async (report: Report, format: ExportFormat = 'json') => {
    scope?.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}` });
    if (workspaceId !== null) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${reportsPath}/${report.id}/export?format=${format}`, {
      headers, signal: scope, cache: 'no-store', redirect: 'error',
    });
    scope?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401 && !scope?.aborted) logout();
      const body: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof body.detail === 'string' ? body.detail : '报告导出失败，请重试');
    }
    await saveExport(response, `${report.title}.${format}`, scope);
  };
}
