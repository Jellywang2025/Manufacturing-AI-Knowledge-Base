import { createContext, useContext, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';

type Query = [URLSearchParams, (params: URLSearchParams) => void];
const BrowserSearch = createContext<Query | undefined>(undefined);

export function BrowserSearchProvider({ children }: { children: ReactNode }) {
  const [params, setParams] = useSearchParams();
  return <BrowserSearch.Provider value={[params, (next) => setParams(next, { replace: true })]}>
    {children}
  </BrowserSearch.Provider>;
}

export function useOptionalSearch() {
  const browser = useContext(BrowserSearch);
  const local = useState(() => new URLSearchParams());
  const [params, setParams] = browser ?? local;
  return [params, (name: string, value?: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value); else next.delete(name);
    setParams(next);
  }, setParams] as const;
}
