import { ApiError, scopedSignal } from '../../../lib/api';
import type { Scene, Snapshot } from '../playbook/api';
import type { ExportFormat } from './DocumentExport';
import { saveExport, type PublishExport } from './saveExport';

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

// 完整投影只在内存比较。对象属性顺序与引用条目顺序的含义不同。
export function reportProjection(report: SavedReport): string {
  return JSON.stringify(report, (_key, value: unknown): unknown => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
    return Object.fromEntries(Object.entries(value).sort(([left], [right]) => left < right ? -1 : left > right ? 1 : 0));
  });
}

export function createReportDownload(token: string, workspaceId: number | null, logout: () => void, scope?: AbortSignal) {
  return async (report: Report, format: ExportFormat = 'json', requestSignal?: AbortSignal, publish?: PublishExport) => {
    const signal = scopedSignal(scope, requestSignal);
    signal?.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}` });
    if (workspaceId !== null) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${reportsPath}/${report.id}/export?format=${format}`, {
      headers, signal, cache: 'no-store', redirect: 'error',
    });
    signal?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401) logout();
      const body: { detail?: unknown } = await response.json().catch(() => ({}));
      signal?.throwIfAborted();
      throw new ApiError(response.status, typeof body.detail === 'string' ? body.detail : '报告导出失败，请重试');
    }
    await saveExport(response, `${report.title}.${format}`, signal, publish);
  };
}
