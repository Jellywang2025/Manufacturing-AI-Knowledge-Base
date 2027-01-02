export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

type ApiOptions = {
  method?: string;
  body?: object;
  signal?: AbortSignal;
  headers?: (headers: Headers) => void;
  blob?: { mediaType: string; errorMessage: string };
};

export type Api = <T>(path: string, options?: ApiOptions) => Promise<T>;

export function createApi(token?: string, workspaceId?: number | null, expired?: () => void, scopeSignal?: AbortSignal): Api {
  return async <T>(path: string, options: ApiOptions = {}) => {
    const { method = 'GET', body, blob } = options;
    const signal = scopedSignal(scopeSignal, options.signal);
    signal?.throwIfAborted();
    const headers = new Headers({ Accept: blob?.mediaType ?? 'application/json' });
    if (token) headers.set('Authorization', `Bearer ${token}`);
    if (workspaceId != null) headers.set('X-Workspace-Id', String(workspaceId));
    const multipart = body instanceof FormData;
    if (body && !multipart) headers.set('Content-Type', 'application/json');
    const response = await fetch(`/api/v1${path}`, {
      headers, method, signal, body: multipart ? body : body ? JSON.stringify(body) : undefined,
      cache: token ? 'no-store' : undefined, ...(blob ? { redirect: 'error' } : {}),
    });
    signal?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401 && !signal?.aborted) expired?.();
      if (blob) throw new ApiError(response.status, blob.errorMessage);
      const value: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof value.detail === 'string' ? value.detail : '请求失败，请稍后重试');
    }
    if (blob && !response.headers.get('Content-Type')?.startsWith(blob.mediaType)) {
      throw new ApiError(response.status, blob.errorMessage);
    }
    options.headers?.(response.headers);
    if (blob) {
      const payload = await response.blob();
      signal?.throwIfAborted();
      return payload as T;
    }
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
