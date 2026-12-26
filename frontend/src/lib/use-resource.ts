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

export function useResource<T>(api: Api, path: string | null, revision = 0, keepPrevious = false, refreshOnFocus = false) {
  const client = useContext(QueryClientContext) ?? standaloneClient;
  const key = identity(api);
  const result = useQuery({
    queryKey: ['resource', key, path, revision],
    enabled: path !== null,
    refetchOnWindowFocus: refreshOnFocus,
    queryFn: ({ signal }) => api<T>(path!, { signal }),
    placeholderData: keepPrevious ? (previous, query) =>
      query?.queryKey[1] === key && query.queryKey[2] === path ? previous : undefined : undefined,
  }, client);
  return {
    value: result.data,
    error: result.isError ? errorMessage(result.error) : undefined,
    errorStatus: result.error instanceof ApiError ? result.error.status : undefined,
  };
}

export function useMutation() {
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
      void client.invalidateQueries({ queryKey: ['notifications'] });
    } catch (error) {
      setResult({ error: errorMessage(error) });
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  return { pending, revision, result, run };
}
