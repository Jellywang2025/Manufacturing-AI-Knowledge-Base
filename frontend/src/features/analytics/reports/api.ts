import { ApiError, scopedSignal, type Api } from '../../../lib/api';
import type { Scene, Snapshot } from '../playbook/api';
import type { ExportFormat } from './DocumentExport';
import { saveExport } from './saveExport';

export const reportRead = 'analytics:report:read';
export const reportsPath = '/analysis/reports';
export type Report = {
  id: number; title: string; scene: Scene; generated_at: string; saved_at: string; can_share: boolean;
};
export type SavedReport = Report & { snapshot: Snapshot | null; data_notice?: string | null };
const projectionHeader = 'X-Report-Projection';
export const projectionUnavailable = '无法确认报告导出范围，请刷新后重试。';
export type ReportReceipt = { report: SavedReport; marker: string | null };
export type PublishReport = (deliver: () => void, marker: string | null) => Promise<void>;

function readMarker(headers: Headers) {
  const value = headers.get(projectionHeader);
  return value !== null && /^[0-9a-f]{64}$/.test(value) ? value : null;
}

export function createReportDetailApi(api: Api): Api {
  return async <T,>(path: string, options?: Parameters<Api>[1]) => {
    let marker: string | null = null;
    const report = await api<SavedReport>(path, {
      ...options,
      headers: (headers) => {
        marker = readMarker(headers);
        options?.headers?.(headers);
      },
    });
    options?.signal?.throwIfAborted();
    const receipt: ReportReceipt = { report, marker };
    return receipt as T;
  };
}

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
  return async (report: Report, format: ExportFormat = 'json', requestSignal?: AbortSignal, publish?: PublishReport) => {
    if (!publish) throw new ApiError(409, projectionUnavailable);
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
    const marker = readMarker(response.headers);
    await saveExport(response, `${report.title}.${format}`, signal, (deliver) => publish(deliver, marker));
  };
}
