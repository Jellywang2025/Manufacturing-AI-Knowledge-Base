import { useEffect, useState, useRef } from 'react';
import { makeQueryClient } from './use-resource';

export function useRequestScope() {
  const [scope] = useState(() => ({ controller: new AbortController(), client: makeQueryClient() }));
  const active = useRef<typeof scope | undefined>(undefined);
  useEffect(() => {
    active.current = scope;
    return () => {
      active.current = undefined;
      // StrictMode 会立即重连同一实例，实际离开才销毁请求和缓存。
      queueMicrotask(() => {
        if (active.current === scope) return;
        scope.controller.abort();
        void scope.client.cancelQueries();
        scope.client.clear();
      });
    };
  }, [scope]);
  return scope;
}
