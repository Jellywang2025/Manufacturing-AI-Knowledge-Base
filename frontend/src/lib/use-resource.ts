import { QueryClient, QueryClientContext, useMutation as useQueryMutation, useQuery } from '@tanstack/react-query';
import { useContext, useRef, useState } from 'react';
import { ApiError, type Api, errorMessage } from './api';

const standaloneClient = makeQueryClient();
const apiKeys = new WeakMap<Api, number>();
let lastKey = 0;

export function makeQueryClient() {
  return new QueryClient({ defaultOptions: {
    queries: { retry: false, gcTime: 0, refetchOnWindowFocus: false },
  } });
}

function identity(api: Api) {
  let key = apiKeys.get(api);
  if (key === undefined) {
    key = ++lastKey;
    apiKeys.set(api, key);
  }
  return key;
}

function useQueryResource<T>(api: Api, path: string | null, revision: number, keepPrevious: boolean,
  refreshOnFocus: boolean, load: (path: string, signal: AbortSignal) => Promise<T>, category = 'resource') {
  const client = useContext(QueryClientContext) ?? standaloneClient;
  const key = identity(api);
  const result = useQuery({
    queryKey: [category, key, path, revision],
    enabled: path !== null,
    refetchOnWindowFocus: refreshOnFocus,
    queryFn: ({ signal }) => load(path!, signal),
    placeholderData: keepPrevious ? (previous, query) =>
      query?.queryKey[1] === key && query.queryKey[2] === path ? previous : undefined : undefined,
  }, client);
  return {
    value: result.data,
    error: result.isError ? errorMessage(result.error) : undefined,
    errorStatus: result.error instanceof ApiError ? result.error.status : undefined,
    pending: result.isPending,
  };
}

export function useResource<T>(api: Api, path: string | null, revision = 0, keepPrevious = false, refreshOnFocus = false) {
  return useQueryResource(api, path, revision, keepPrevious, refreshOnFocus, (url, signal) => api<T>(url, { signal }));
}

export function usePagedResource<T>(api: Api, path: string | null, revision = 0) {
  return useQueryResource(api, path, revision, false, false, async (url, signal) => {
    let total: string | null = null;
    const items = await api<T[]>(url, { signal, headers: (headers) => { total = headers.get('X-Total-Count'); } });
    const count = Number(total);
    if (total === null || !Number.isSafeInteger(count) || count < items.length) {
      throw new ApiError(502, '列表总数不可用，请刷新后重试。');
    }
    return { items, total: count };
  }, 'paged-resource');
}

export function refreshNotifications(client: QueryClient, source?: 'sync') {
  const filters = { queryKey: ['notifications'], type: 'active' as const,
    predicate: source ? ({ queryKey }: { queryKey: readonly unknown[] }) => queryKey[2] === source : undefined };
  void client.cancelQueries(filters);
  return client.invalidateQueries(filters);
}

export function useMutation({ refreshNotificationsOnSuccess = true }: { refreshNotificationsOnSuccess?: boolean } = {}) {
  const client = useContext(QueryClientContext) ?? standaloneClient;
  const [pending, setPending] = useState(false);
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ error?: string; message?: string }>({});
  const busy = useRef(false);
  const mutation = useQueryMutation({ mutationFn: (operation: () => Promise<void>) => operation(), gcTime: 0 }, client);

  async function run(operation: () => Promise<void>, message: string) {
    if (busy.current) return;
    busy.current = true;
    setResult({});
    setPending(true);
    try {
      await mutation.mutateAsync(operation);
      setResult({ message });
      setRevision((value) => value + 1);
      if (refreshNotificationsOnSuccess) void refreshNotifications(client);
    } catch (error) {
      setResult({ error: errorMessage(error) });
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  return { pending, revision, result, run };
}
