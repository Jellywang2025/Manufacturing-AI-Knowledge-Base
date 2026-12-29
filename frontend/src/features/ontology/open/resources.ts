import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { Api } from '../../../lib/api';

export function useOntologyList<Row>(api: Api, path: string, enabled: boolean, filters: Record<string, string> = {}, revision = 0) {
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(20);
  const [keyword, setKeyword] = useState('');
  const params = new URLSearchParams({ ...filters, limit: String(size), offset: String((page - 1) * size) });
  if (keyword.trim()) params.set('q', keyword.trim());
  const query = useQuery({ queryKey: ['open-ontology', path, params.toString(), revision], enabled,
    queryFn: async ({ signal }) => {
      let total = 0;
      const rows = await api<Row[]>(`${path}?${params}`, { signal,
        headers: (headers) => { total = Number(headers.get('X-Total-Count')); },
      });
      return { rows, total };
    },
  });
  return { query, remote: {
    page, size, keyword, total: query.data?.total ?? 0,
    onPage: (next: number, nextSize: number) => { setPage(next); setSize(nextSize); },
    onKeyword: (next: string) => { setKeyword(next); setPage(1); },
  }, resetPage: () => setPage(1) };
}
