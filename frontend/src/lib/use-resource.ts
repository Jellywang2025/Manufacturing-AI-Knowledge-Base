import { useEffect, useState } from 'react';
import { ApiError, type Api, errorMessage } from './api';

type ResourceResult<T> = { value?: T; error?: string; errorStatus?: number };

// 客户端应在凭据或工作空间变化时重新创建，通常通过 useMemo 保持其余渲染稳定。
export function useResource<T>(api: Api, path: string | null, revision = 0, keepPrevious = false): ResourceResult<T> {
  const [state, setState] = useState<ResourceResult<T> & { api: Api; path: string; revision: number }>();
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    api<T>(path, { signal: controller.signal }).then(
      (value) => { if (!controller.signal.aborted) setState({ api, path, revision, value }); },
      (error: unknown) => {
        if (!controller.signal.aborted) setState({
          api, path, revision, error: errorMessage(error), errorStatus: error instanceof ApiError ? error.status : undefined,
        });
      },
    );
    return () => controller.abort();
  }, [api, path, revision]);
  return state?.api === api && state.path === path && (state.revision === revision || keepPrevious) ? state : {};
}

export function useMutation() {
  const [pending, setPending] = useState(false);
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ error?: string; message?: string }>({});

  async function run(operation: () => Promise<void>, message: string) {
    setResult({});
    setPending(true);
    try {
      await operation();
      setResult({ message });
      setRevision((value) => value + 1);
    } catch (error) {
      setResult({ error: errorMessage(error) });
    } finally {
      setPending(false);
    }
  }

  return { pending, revision, result, run };
}
