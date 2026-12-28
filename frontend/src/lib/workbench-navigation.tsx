import { createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef, type ReactNode } from 'react';
import { useBeforeUnload, useBlocker } from 'react-router-dom';

type LeaveGuard = {
  active: () => boolean;
  request: (proceed: () => void, stay?: () => void) => void;
};

type Navigation = {
  register: (guard: LeaveGuard) => () => void;
  run: (action: () => void) => void;
  bypass: (action: () => void) => void;
};

const direct = (action: () => void) => action();
const NavigationContext = createContext<Navigation>({
  register: () => () => undefined, run: direct, bypass: direct,
});

export function WorkbenchNavigationProvider({ children }: { children: ReactNode }) {
  const guard = useRef<LeaveGuard | null>(null);
  const permitted = useRef(false);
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
        if (guard.current?.active()) guard.current.request(() => bypass(action));
        else bypass(action);
      },
      bypass,
    };
  }, []);
  const confirmation = useRef<{ guard: LeaveGuard } | null>(null);
  const blocker = useBlocker(({ currentLocation, nextLocation, historyAction }) => {
    // 确认未决时，同页历史条目也必须留在原位置，才能执行第一次后退。
    const pendingHistoryMove = historyAction === 'POP' && confirmation.current?.guard === guard.current
      && currentLocation.key !== nextLocation.key;
    return !permitted.current && (currentLocation.pathname !== nextLocation.pathname || pendingHistoryMove)
      && Boolean(guard.current?.active());
  });
  const currentBlocker = useRef(blocker);
  useLayoutEffect(() => { currentBlocker.current = blocker; }, [blocker]);
  useEffect(() => {
    if (blocker.state !== 'blocked') return;
    const active = guard.current;
    if (!active?.active()) {
      blocker.reset();
      return;
    }
    if (confirmation.current?.guard === active) return;
    const original = blocker;
    const intent = { guard: active };
    confirmation.current = intent;
    // 重复后退会替换路由拦截对象，当前确认仍负责第一次离开动作。
    function finish(leave: boolean) {
      if (confirmation.current !== intent) return;
      confirmation.current = null;
      const current = currentBlocker.current;
      if (current.state !== 'blocked') return;
      if (!leave || guard.current !== active) current.reset();
      else if (current.location.key === original.location.key) current.proceed();
      else original.proceed();
    }
    active.request(() => finish(true), () => finish(false));
  }, [blocker]);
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
