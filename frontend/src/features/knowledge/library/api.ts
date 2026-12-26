import { scopedSignal, ApiError } from '../../../lib/api';

export type Space = { id: number; name: string };
export type Scope = 'UNSET' | 'COMPANY' | 'DEPT' | 'USER' | 'COMBINED';
export type Access = 'READ' | 'DISCOVER' | 'DENY';
export type FileStatus = 'UNKNOWN' | 'ACTIVE' | 'DRAFT' | 'DEPRECATED';

export const scopeNames: Record<Scope, string> = {
  UNSET: '未开放', COMPANY: '全公司', DEPT: '按部门', USER: '指定个人', COMBINED: '组合',
};

export const accessNames: Record<Access, string> = {
  READ: '可阅读', DISCOVER: '仅能看到文件名', DENY: '无权访问',
};

export const statusNames: Record<FileStatus, string> = {
  UNKNOWN: '状态不明', ACTIVE: '有效', DRAFT: '草稿', DEPRECATED: '已失效',
};

export type Acl = {
  scope_type: Scope;
  user_grants: { user_id: number; access: Access }[];
  department_grants: { dept_id: number; include_children: boolean }[];
  allow_download: boolean;
  revision?: string;
};

export type UploadMetadata = Acl & { version: string | null; status: FileStatus };
export type LibraryDocument = {
  id: number;
  filename: string;
  can_read: boolean;
  can_download: boolean;
  can_manage?: boolean;
  space_id?: number;
  version?: string | null;
  status?: FileStatus;
  allow_download?: boolean;
  excluded_from_formal_qa?: boolean;
};

export type Person = { id: number; username: string };
export type GrantOptions = {
  users: Person[];
  departments: { id: number; name: string; parent_id: number | null }[];
};
export type PermissionLog = {
  id: number;
  actor_name: string;
  subject_dept_id: number | null;
  subject_name: string | null;
  field: 'access' | 'scope' | 'download' | 'department' | 'personal';
  old_access: string | null;
  new_access: string | null;
  old_personal_access?: Access | 'UNSET' | null;
  new_personal_access?: Access | 'UNSET' | null;
  created_at: string;
};

export const libraryPath = '/knowledge/library';
export const spacesPath = '/knowledge/spaces';
export const documentPath = (id: string | number) => `/knowledge/documents/${id}`;

export function controlledPreviewPage(id: number, url?: string | null) {
  const path = `/api/v1${documentPath(id)}/preview`;
  if (url === path) return 1;
  if (!url?.startsWith(`${path}?page=`)) return undefined;
  const page = Number(url.slice(path.length + '?page='.length));
  return Number.isSafeInteger(page) && page > 0 && url === `${path}?page=${page}` ? page : undefined;
}

export function createLibraryTransfer(token: string, workspaceId: number | null, expired: () => void, scope?: AbortSignal) {
  async function request(path: string, signal: AbortSignal, body?: FormData) {
    signal = scopedSignal(scope, signal);
    signal.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}` });
    if (workspaceId != null) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${path}`, {
      method: body ? 'POST' : 'GET', headers, body, signal, cache: 'no-store', redirect: 'error',
    });
    if (!response.ok) {
      if (response.status === 401 && !signal.aborted) expired();
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '资料操作失败，请重试');
    }
    return response;
  }

  return {
    async upload(spaceId: number, file: File, metadata: UploadMetadata, signal: AbortSignal) {
      const form = new FormData();
      form.set('file', file);
      form.set('metadata', JSON.stringify(metadata));
      await request(`${spacesPath}/${spaceId}/documents`, signal, form);
    },
    async preview(id: number, page: number, signal: AbortSignal) {
      const response = await request(`${documentPath(id)}/preview?page=${page}`, signal);
      const parts = response.headers.get('X-Page-Content-Box')?.split(',').map(Number);
      const bounds: [number, number, number, number] | undefined = parts?.length === 4
        && parts.every((coordinate) => Number.isFinite(coordinate) && coordinate >= 0 && coordinate <= 1)
        ? [parts[0], parts[1], parts[2], parts[3]] : undefined;
      return { blob: await response.blob(), pages: Number(response.headers.get('X-Page-Count') ?? 1), bounds };
    },
    async download(item: LibraryDocument, signal: AbortSignal) {
      const response = await request(`${documentPath(item.id)}/download`, signal);
      const contents = await response.blob();
      if (signal.aborted) return;
      const url = URL.createObjectURL(contents);
      const link = document.createElement('a');
      link.href = url;
      link.download = item.filename;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  };
}

export type LibraryTransfer = ReturnType<typeof createLibraryTransfer>;
