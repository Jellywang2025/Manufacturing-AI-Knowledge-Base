import { createContext, useContext, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';

type SearchOptions = { replace?: boolean };
type Query = [URLSearchParams, (params: URLSearchParams, options?: SearchOptions) => void];
const BrowserSearch = createContext<Query | undefined>(undefined);

export function BrowserSearchProvider({ children }: { children: ReactNode }) {
  const [params, setParams] = useSearchParams();
  return <BrowserSearch.Provider value={[params, (next, options) => setParams(next, { replace: true, ...options })]}>
    {children}
  </BrowserSearch.Provider>;
}

export function useOptionalSearch() {
  const browser = useContext(BrowserSearch);
  const local = useState(() => new URLSearchParams());
  const params = browser?.[0] ?? local[0];
  function setParams(next: URLSearchParams, options?: SearchOptions) {
    if (browser) browser[1](next, options);
    else local[1](next);
  }
  return [params, (name: string, value?: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value); else next.delete(name);
    setParams(next);
  }, setParams] as const;
}
