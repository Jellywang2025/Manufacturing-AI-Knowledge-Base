import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, type ReactNode } from 'react';
import { useBeforeUnload, useBlocker } from 'react-router-dom';

type LeaveGuard = {
  active: () => boolean;
  request: (proceed: () => void, stay?: () => void) => void;
};

type Navigation = {
  register: (guard: LeaveGuard) => () => void;
  run: (action: () => void) => void;
  bypass: (action: () => void) => void;
  isConfirmingLeave: () => boolean;
};

const direct = (action: () => void) => action();
const NavigationContext = createContext<Navigation>({
  register: () => () => undefined, run: direct, bypass: direct, isConfirmingLeave: () => false,
});

export function WorkbenchNavigationProvider({ children }: { children: ReactNode }) {
  const guard = useRef<LeaveGuard | null>(null);
  const permitted = useRef(false);
  const confirmation = useRef<{ guard: LeaveGuard } | null>(null);
  const isConfirmingLeave = useCallback(() => confirmation.current?.guard === guard.current, []);
  const blocker = useBlocker(({ currentLocation, nextLocation, historyAction }) => {
    // 确认未决时，同页后退也必须留在原历史条目。
    const pendingHistoryMove = historyAction === 'POP' && isConfirmingLeave()
      && currentLocation.key !== nextLocation.key;
    return !permitted.current && (currentLocation.pathname !== nextLocation.pathname || pendingHistoryMove)
      && Boolean(guard.current?.active());
  });
  const currentBlocker = useRef(blocker);
  useLayoutEffect(() => { currentBlocker.current = blocker; }, [blocker]);

  const confirm = useCallback((active: LeaveGuard, proceed: () => void) => {
    if (confirmation.current?.guard === active) return;
    const intent = { guard: active };
    confirmation.current = intent;
    function finish(leave: boolean) {
      if (confirmation.current !== intent) return;
      confirmation.current = null;
      if (leave && guard.current === active) proceed();
      else {
        const current = currentBlocker.current;
        if (current.state === 'blocked') current.reset();
      }
    }
    active.request(() => finish(true), () => finish(false));
  }, []);

  const navigation = useMemo<Navigation>(() => {
    function bypass(action: () => void) {
      const previous = permitted.current;
      permitted.current = true;
      try {
        action();
      } finally {
        permitted.current = previous;
      }
    }
    return {
      register(next) {
        guard.current = next;
        return () => { if (guard.current === next) guard.current = null; };
      },
      run(action) {
        const active = guard.current;
        if (!active?.active()) {
          bypass(action);
          return;
        }
        confirm(active, () => {
          const current = currentBlocker.current;
          if (current.state === 'blocked') current.reset();
          bypass(action);
        });
      },
      bypass,
      isConfirmingLeave,
    };
  }, [confirm, isConfirmingLeave]);
  useEffect(() => {
    if (blocker.state !== 'blocked') return;
    const active = guard.current;
    if (!active?.active()) {
      blocker.reset();
      return;
    }
    const original = blocker;
    // 重复后退会替换路由拦截对象，当前确认仍负责第一次离开动作。
    confirm(active, () => {
      const current = currentBlocker.current;
      if (current.state !== 'blocked') return;
      if (current.location.key === original.location.key) current.proceed();
      else original.proceed();
    });
  }, [blocker, confirm]);
  useBeforeUnload((event) => {
    if (guard.current?.active()) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
  return <NavigationContext.Provider value={navigation}>{children}</NavigationContext.Provider>;
}

export function useWorkbenchNavigation() {
  return useContext(NavigationContext);
}

export function useWorkbenchLeaveGuard(active: boolean, request: LeaveGuard['request']) {
  const { register } = useWorkbenchNavigation();
  const latest = useRef({ active, request });
  useLayoutEffect(() => { latest.current = { active, request }; }, [active, request]);
  useLayoutEffect(() => register({
    active: () => latest.current.active,
    request: (proceed, stay) => latest.current.request(proceed, stay),
  }), [register]);
}
