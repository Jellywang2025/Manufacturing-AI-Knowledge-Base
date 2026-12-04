import { useEffect, useRef, useState } from 'react';
import { errorMessage, type Api } from '../../../lib/api';
import { endpoints, type Binding, type Source, type SourceRef } from './types';

export type ColumnLookup = { columns: string[]; pending?: boolean; error?: string };

export type SourceColumns = {
  forBinding: (source: SourceRef) => ColumnLookup;
  forJoin: (table: string) => ColumnLookup;
};

function batchColumnsUrl(source: SourceRef) {
  if (source.batch_id == null && source.sheet_name == null) return;
  const query = new URLSearchParams({ table_name: source.table_name });
  if (source.batch_id != null) query.set('batch_id', String(source.batch_id));
  if (source.sheet_name != null) query.set('sheet_name', source.sheet_name);
  return `${endpoints}/sources/columns?${query}`;
}

export function useSourceColumns(api: Api, sources: Source[], bindings: Binding[]): SourceColumns {
  const requests = JSON.stringify([...new Set(bindings.map((item) => batchColumnsUrl(item.source))
    .filter((url) => url !== undefined))].sort());
  const successful = useRef<{ api: Api; paths: Set<string> }>(null);
  const [results, setResults] = useState<{ api: Api; byUrl: Record<string, ColumnLookup> }>();
  useEffect(() => {
    const controller = new AbortController();
    if (successful.current?.api !== api) successful.current = { api, paths: new Set() };
    const { paths } = successful.current;
    const needed: string[] = JSON.parse(requests);
    function finish(url: string, lookup: ColumnLookup) {
      if (controller.signal.aborted) return;
      if (!lookup.error) paths.add(url);
      setResults((current) => ({
        api,
        byUrl: { ...(current?.api === api ? current.byUrl : {}), [url]: lookup },
      }));
    }
    for (const url of needed) {
      if (paths.has(url)) continue;
      void api<string[]>(url, { signal: controller.signal }).then(
        (columns) => finish(url, { columns }),
        (error: unknown) => finish(url, { columns: [], error: errorMessage(error) }),
      );
    }
    return () => controller.abort();
  }, [api, requests]);

  function forBinding(source: SourceRef): ColumnLookup {
    const url = batchColumnsUrl(source);
    if (url) {
      const loaded = results?.api === api ? results.byUrl[url] : undefined;
      return loaded ?? { columns: [], pending: true };
    }
    return { columns: sources.find((item) => item.table_name === source.table_name)?.columns ?? [] };
  }

  function forJoin(table: string): ColumnLookup {
    const lookups = bindings
      .filter((item) => item.source.table_name === table)
      .map((item) => forBinding(item.source));
    return {
      columns: [...new Set(lookups.flatMap((lookup) => lookup.columns))],
      pending: lookups.some((lookup) => lookup.pending),
      error: lookups.find((lookup) => lookup.error)?.error,
    };
  }

  return { forBinding, forJoin };
}
