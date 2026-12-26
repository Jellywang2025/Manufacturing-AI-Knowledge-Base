import { useEffect, useState } from 'react';
import { scopedSignal, ApiError, errorMessage, type Api } from '../../lib/api';

export const fdePaths = {
  checklist: '/fde/checklists',
  items: '/fde/checklists/items',
  notes: '/fde/checklists/notes',
  attachments: '/fde/checklists/attachments',
  archive: '/fde/archive',
};

export type ItemStatus = 'PENDING' | 'COMPLETED' | 'SKIPPED';

export type ChecklistItem = {
  id: number;
  stage_code: string;
  stage_name: string;
  title: string;
  guide: string;
  tool_path: string | null;
  status: ItemStatus;
  completed_by: number | null;
  completed_by_name: string | null;
  completed_at: string | null;
  sort_order: number;
  note_count: number;
  attachment_count: number;
  deletion_pending: boolean;
};

export type ItemInput = Pick<ChecklistItem, 'stage_code' | 'title' | 'guide' | 'tool_path' | 'sort_order'>;
export type Progress = { total: number; completed: number; skipped: number; progress: number };
export type Stage = Progress & Pick<ChecklistItem, 'stage_code' | 'stage_name'>;
export type Checklist = { summary: Progress & { stages: Stage[] }; items: ChecklistItem[] };

export type ArchiveNote = {
  id: number;
  item_title: string;
  content: string;
  created_by: number | null;
  author_name: string | null;
  created_at: string;
  updated_at: string | null;
};

export type ArchiveAttachment = {
  id: number;
  item_title: string;
  filename: string;
  size_bytes: number;
  created_at: string;
  deletion_pending: boolean;
};

export type Archive = { notes: ArchiveNote[]; attachments: ArchiveAttachment[] };

export const maxAttachmentMiB = 25;

export function createAttachmentTransfer(token: string, workspaceId: number | null, expired: () => void, scope?: AbortSignal) {
  async function request(path: string, body?: FormData, signal?: AbortSignal) {
    signal = scopedSignal(scope, signal);
    signal?.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}` });
    if (workspaceId != null) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${path}`, { method: body ? 'POST' : 'GET', headers, body, signal });
    if (!response.ok) {
      if (response.status === 401 && !signal?.aborted) expired();
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '附件操作失败，请稍后重试');
    }
    return response;
  }

  return {
    async upload(itemId: number, file: File) {
      if (file.size > maxAttachmentMiB * 1024 * 1024) {
        throw new ApiError(413, `附件不能超过 ${maxAttachmentMiB} MiB`);
      }
      const data = new FormData();
      data.set('file', file);
      await request(`${fdePaths.items}/${itemId}/attachments`, data);
    },
    async download(attachment: ArchiveAttachment, signal: AbortSignal) {
      const response = await request(`${fdePaths.attachments}/${attachment.id}/download`, undefined, signal);
      const contents = await response.blob();
      if (signal.aborted) return;
      const url = URL.createObjectURL(contents);
      const link = document.createElement('a');
      link.href = url;
      link.download = attachment.filename;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  };
}

export type AttachmentTransfer = ReturnType<typeof createAttachmentTransfer>;

type Resource<T> = { api: Api; path: string; value?: T; error?: string };

// 保留同一工作空间的列表和正在编辑的状态，后台刷新备注与附件计数。
export function useFdeResource<T>(api: Api, path: string, revision: number): { value?: T; error?: string } {
  const [state, setState] = useState<Resource<T>>();
  useEffect(() => {
    const controller = new AbortController();
    api<T>(path, { signal: controller.signal }).then(
      (value) => {
        if (!controller.signal.aborted) setState({ api, path, value });
      },
      (error: unknown) => {
        const lostAccess = error instanceof ApiError && [401, 403, 404].includes(error.status);
        if (!controller.signal.aborted) setState((previous) => ({
          api,
          path,
          value: !lostAccess && previous?.api === api && previous.path === path ? previous.value : undefined,
          error: errorMessage(error),
        }));
      },
    );
    return () => controller.abort();
  }, [api, path, revision]);
  return state?.api === api && state.path === path ? state : {};
}
