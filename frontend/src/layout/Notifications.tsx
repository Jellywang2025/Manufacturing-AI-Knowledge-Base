import { focusManager, useQueries, useQueryClient } from '@tanstack/react-query';
import { Alert, Badge, Button, Empty, List, Spin } from 'antd';
import { useEffect, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { WorkbenchDrawer } from '../components/WorkbenchDrawer';
import { ingestionPath, type Batch } from '../features/ingestion/extract-and-load/api';
import { gaps, type DataGap } from '../features/ingestion/quality-and-gap/api';
import { spacesPath, type Space } from '../features/knowledge/library/api';
import type { ReviewItem } from '../features/knowledge/review/api';
import { ApiError, type Api } from '../lib/api';
import { refreshNotifications } from '../lib/use-resource';
import { paths } from '../routes/registry';
import type { PageContext } from '../routes/page';

type Notice = { title: string; url: string; count?: number };
type NoticeResult = { notices: Notice[]; denied?: true; incomplete?: true };
const drafts = '/services/mcp/fde/drafts';

function accessDenied(error: unknown) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

async function count<T>(api: Api, path: string, signal: AbortSignal) {
  let total: string | null = null;
  const items = await api<T[]>(path, { signal, headers: (headers) => { total = headers.get('X-Total-Count'); } });
  const parsed = Number(total);
  if (total === null || !Number.isSafeInteger(parsed) || parsed < items.length) {
    throw new Error('列表总数不可用');
  }
  return parsed;
}

async function ocrNotices(api: Api, signal: AbortSignal): Promise<NoticeResult> {
  const spaces = await api<Space[]>(spacesPath, { signal });
  const notices: Notice[] = [];
  let incomplete: true | undefined;
  for (const space of spaces) {
    signal.throwIfAborted();
    let queue: ReviewItem[];
    try {
      queue = await api<ReviewItem[]>(`${spacesPath}/${space.id}/review-items`, { signal });
    } catch (error) {
      signal.throwIfAborted();
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) throw error;
      if (!accessDenied(error)) incomplete = true;
      continue;
    }
    const documents = new Set(queue.filter((item) => item.can_review && item.status !== 'CONFIRMED').map((item) => item.document_id));
    if (documents.size) notices.push({
      title: `${space.name} · 待复核 OCR`, url: `${paths.library}?space=${space.id}&review=1`, count: documents.size,
    });
  }
  return { notices, incomplete };
}

async function syncFailures(api: Api, signal: AbortSignal) {
  const notices: Notice[] = [];
  const pageSize = 50;
  for (let offset = 0; notices.length < 3; offset += pageSize) {
    const items = await api<Batch[]>(`${ingestionPath}/batches?status=failed&limit=${pageSize}&offset=${offset}`, { signal });
    for (const item of items) {
      if (item.datasource_id == null || item.status !== 'failed') continue;
      notices.push({
        title: `${item.source_system} · 同步失败 · 批次 ${item.batch_id}`,
        url: `${paths.sources}?section=sources&batch=${item.batch_id}`,
      });
      if (notices.length === 3) break;
    }
    if (items.length < pageSize) break;
  }
  return notices;
}

export function Notifications({ context, open, toggle, icon }: {
  context: PageContext; open: boolean; toggle: () => void; icon: ReactNode;
}) {
  const { api, workspace, allows, profile, wrongWorkspace } = context;
  const client = useQueryClient();
  const scope = !wrongWorkspace && workspace ? `${profile.user_id}:${workspace.id}` : undefined;
  const definitions = [
    {
      name: 'drafts', allowed: profile.is_fde_admin,
      read: async (signal: AbortSignal): Promise<NoticeResult> => {
        const total = await count(api, `${drafts}?status=PENDING&limit=1`, signal);
        return { notices: total ? [{ title: '待审 FDE 治理草案', url: paths.fdeGovernance, count: total }] : [] };
      },
    },
    {
      name: 'ocr', allowed: allows('knowledge:read') && allows('knowledge:manage'),
      read: (signal: AbortSignal) => ocrNotices(api, signal),
    },
    {
      name: 'gaps', allowed: allows('ingestion:gap:read'),
      read: async (signal: AbortSignal): Promise<NoticeResult> => {
        const open = await count<DataGap>(api, `${gaps}?status=OPEN&limit=1`, signal);
        const inProgress = await count<DataGap>(api, `${gaps}?status=IN_PROGRESS&limit=1`, signal);
        const total = open + inProgress;
        return { notices: total ? [{ title: '未关闭 Data Gap', url: `${paths.dataQuality}?section=gaps&gapStatus=open`, count: total }] : [] };
      },
    },
    {
      name: 'sync', allowed: allows('ingestion:read'),
      read: async (signal: AbortSignal): Promise<NoticeResult> => ({ notices: await syncFailures(api, signal) }),
    },
  ];
  const active = scope ? definitions.filter(({ allowed }) => allowed) : [];
  const permittedSources = active.map(({ name }) => name).join(',');
  const sources = useQueries({ queries: active.map(({ name, read }) => {
    const queryKey = ['notifications', scope, name];
    return {
      queryKey,
      enabled: !client.getQueryData<NoticeResult>(queryKey)?.denied,
      queryFn: async ({ signal }: { signal: AbortSignal }): Promise<NoticeResult> => {
        const previous = client.getQueryData<NoticeResult>(queryKey);
        if (previous?.denied) return previous;
        try {
          const result = await read(signal);
          signal.throwIfAborted();
          return result;
        } catch (error) {
          signal.throwIfAborted();
          if (accessDenied(error)) return { notices: [], denied: true };
          throw error;
        }
      },
    };
  }) });

  useEffect(() => {
    const permitted = new Set(permittedSources.split(','));
    for (const { queryKey } of client.getQueryCache().findAll({ queryKey: ['notifications'] })) {
      if (queryKey[1] === scope && typeof queryKey[2] === 'string' && permitted.has(queryKey[2])) continue;
      void client.cancelQueries({ queryKey, exact: true });
      client.removeQueries({ queryKey, exact: true });
    }
  }, [permittedSources, client, scope]);

  useEffect(() => focusManager.subscribe((focused) => {
    if (focused) void refreshNotifications(client);
  }), [client]);

  const ready = sources.filter((source) => source.isSuccess && source.fetchStatus === 'idle');
  const notices = ready.flatMap((source) => source.data?.notices ?? []);
  const loading = sources.some((source) => source.isFetching);
  const failed = sources.some((source) => source.isError || source.fetchStatus === 'paused')
    || ready.some((source) => source.data?.incomplete);

  function openDrawer() {
    if (!open) void refreshNotifications(client);
    toggle();
  }

  function destination(url: string) {
    if (!profile.is_fde_admin || !workspace) return url;
    const [path, search] = url.split('?');
    const params = new URLSearchParams(search);
    params.set('workspace', String(workspace.id));
    return `${path}?${params}`;
  }

  return <>
    <Badge dot={notices.length > 0}><Button type="text" aria-label="通知消息中心" title="通知消息中心" icon={icon}
      onClick={openDrawer} /></Badge>
    {open && <WorkbenchDrawer title="通知消息中心" onDismiss={toggle}>
      {failed && <Alert type="warning" message="部分通知暂时无法读取" />}
      {loading && <Spin aria-label="正在加载通知" />}
      {notices.length > 0 && <List dataSource={notices} rowKey="url" renderItem={(notice) =>
        <List.Item><Link to={destination(notice.url)} onClick={toggle}>{notice.title}{notice.count !== undefined && `（${notice.count}）`}</Link></List.Item>} />}
      {!loading && !failed && !notices.length && <Empty description="没有待处理通知" />}
    </WorkbenchDrawer>}
  </>;
}
