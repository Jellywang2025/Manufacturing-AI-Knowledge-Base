import { createContext, useEffect, useMemo } from 'react';
import type { Api } from '../../lib/api';

export const HistoryBusinessActive = createContext<(() => boolean) | null>(null);

// 既保留工作台请求的企业作用域，又让同一路径的历史读取拥有独立查询身份。
export function useHistoryRequestApi(api: Api, scope: string | false = '') {
  return useMemo<Api>(() => async function read<T>(path: string, options?: Parameters<Api>[1]) {
    if (scope === false) throw new DOMException('已离开历史视图', 'AbortError');
    const result = await api<T>(path, options);
    options?.signal?.throwIfAborted();
    return result;
  }, [api, scope]);
}

export function useHistoryRecheck(enabled: boolean, refresh: () => void, onHide?: () => void) {
  useEffect(() => {
    if (!enabled) return;
    function recheck() {
      if (document.visibilityState !== 'hidden') refresh();
      else onHide?.();
    }
    window.addEventListener('focus', recheck);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      document.removeEventListener('visibilitychange', recheck);
    };
  }, [enabled, onHide, refresh]);
}
