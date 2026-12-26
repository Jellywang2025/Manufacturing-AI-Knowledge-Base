export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

export type Api = <T>(path: string, options?: { method?: string; body?: object; signal?: AbortSignal; headers?: (headers: Headers) => void }) => Promise<T>;

export function createApi(token?: string, workspaceId?: number | null, expired?: () => void, scopeSignal?: AbortSignal): Api {
  return async <T>(path: string, options: { method?: string; body?: object; signal?: AbortSignal; headers?: (headers: Headers) => void } = {}) => {
    const { method = 'GET', body } = options;
    const signal = scopedSignal(scopeSignal, options.signal);
    signal?.throwIfAborted();
    const headers = new Headers({ Accept: 'application/json' });
    if (token) headers.set('Authorization', `Bearer ${token}`);
    if (workspaceId != null) headers.set('X-Workspace-Id', String(workspaceId));
    if (body) headers.set('Content-Type', 'application/json');
    const response = await fetch(`/api/v1${path}`, {
      headers, method, signal, body: body ? JSON.stringify(body) : undefined,
      cache: token ? 'no-store' : undefined,
    });
    signal?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401 && !signal?.aborted) expired?.();
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '请求失败，请稍后重试');
    }
    options.headers?.(response.headers);
    return (response.status === 204 ? undefined : await response.json()) as T;
  };
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : '暂时无法连接，请重试';
}

export function scopedSignal(scope: AbortSignal | undefined, request: AbortSignal): AbortSignal;
export function scopedSignal(scope?: AbortSignal, request?: AbortSignal): AbortSignal | undefined;
export function scopedSignal(scope?: AbortSignal, request?: AbortSignal) {
  return scope && request ? AbortSignal.any([scope, request]) : scope ?? request;
}
