import { useEffect } from 'react';

export function useHistoryRecheck(enabled: boolean, refresh: () => void) {
  useEffect(() => {
    if (!enabled) return;
    function recheck() {
      if (document.visibilityState !== 'hidden') refresh();
    }
    window.addEventListener('focus', recheck);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      document.removeEventListener('visibilitychange', recheck);
    };
  }, [enabled, refresh]);
}
