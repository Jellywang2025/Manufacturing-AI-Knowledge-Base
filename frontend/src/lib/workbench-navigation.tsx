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
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    !permitted.current && currentLocation.pathname !== nextLocation.pathname && Boolean(guard.current?.active()));
  const currentBlocker = useRef(blocker);
  useLayoutEffect(() => { currentBlocker.current = blocker; }, [blocker]);
  useEffect(() => {
    if (blocker.state !== 'blocked') return;
    const active = guard.current;
    const proceed = () => { if (currentBlocker.current === blocker) blocker.proceed(); };
    const stay = () => { if (currentBlocker.current === blocker) blocker.reset(); };
    if (active) active.request(proceed, stay);
    else blocker.reset();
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
