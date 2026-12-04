import { useEffect, useRef, useState } from 'react';
import { errorMessage, type Api } from '../../../lib/api';
import {
  endpoints, isStandardEndpoint, sameJoinPort, standardEndpoints, standardJoinPaths,
  type Binding, type Join, type JoinPath, type Source, type SourceRef,
} from './types';

export type ColumnLookup = { columns: string[]; pending?: boolean; error?: string };
export type JoinLookup = ColumnLookup & { manualColumns: string[]; ambiguousColumns: string[] };

export type SourceColumns = {
  forBinding: (source: SourceRef) => ColumnLookup;
  forJoin: (table: string) => JoinLookup;
  forScope: (join: Join, side: 'from' | 'to') => ColumnLookup;
  standardPaths: (join: Join) => JoinPath[];
  canJoinAll: (join: Join) => boolean;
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
    const needed = new Set<string>(JSON.parse(requests));
    for (const url of paths) if (!needed.has(url)) paths.delete(url);
    setResults((current) => {
      if (current?.api !== api) return current;
      const entries = Object.entries(current.byUrl);
      const active = entries.filter(([url]) => needed.has(url));
      return active.length === entries.length ? current : { api, byUrl: Object.fromEntries(active) };
    });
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

  function hasColumn(source: SourceRef, column: string) {
    return forBinding(source).columns.includes(column);
  }

  function forJoin(table: string): JoinLookup {
    const bound = bindings.filter((item) => item.source.table_name === table);
    const selected = bound.map(({ source }) => ({ source, lookup: forBinding(source) }));
    const pending = selected.some(({ lookup }) => lookup.pending);
    const error = selected.find(({ lookup }) => lookup.error)?.lookup.error;
    const uses = new Map<string, Set<number | undefined>>();
    for (const { source, lookup } of selected) {
      for (const column of lookup.columns) {
        const batches = uses.get(column) ?? new Set<number | undefined>();
        batches.add(source.batch_id ?? undefined);
        uses.set(column, batches);
      }
    }
    // 源列若在已配置的批次内缺失，不能借另一绑定的同名列把线重新连上。
    const missing = new Set(bound.flatMap(({ source, fields }) =>
      Object.values(fields).filter((column) => !hasColumn(source, column))));
    const manualColumns = [...uses].filter(([column, batches]) =>
      batches.size === 1 && !missing.has(column) && !pending && !error).map(([column]) => column);
    const columns = [...uses.keys()].filter((column) => manualColumns.includes(column)
      || bound.some((binding) => isStandardEndpoint(binding, column) && hasColumn(binding.source, column)));
    return {
      columns, manualColumns, pending, error,
      ambiguousColumns: [...uses].filter(([column, batches]) => batches.size > 1 && !missing.has(column))
        .map(([column]) => column),
    };
  }

  function forScope(join: Join, side: 'from' | 'to'): ColumnLookup {
    const endpoints = standardEndpoints(join, bindings).filter(({ path }) => path === join.path);
    const opposite = side === 'from' ? 'to' : 'from';
    const oppositeColumn = opposite === 'from' ? join.from_column : join.to_column;
    const paired = endpoints.filter(({ [opposite]: { source, column } }) =>
      column === oppositeColumn && hasColumn(source, column));
    const lookups = (paired.length ? paired : endpoints)
      .map((relation) => ({ ...forBinding(relation[side].source), column: relation[side].column }));
    return {
      columns: [...new Set(lookups.filter((lookup) => lookup.columns.includes(lookup.column))
        .map((lookup) => lookup.column))],
      pending: lookups.some((lookup) => lookup.pending),
      error: lookups.find((lookup) => lookup.error)?.error,
    };
  }

  function canJoinAll(join: Join) {
    return !sameJoinPort(join)
      && forJoin(join.from_table).manualColumns.includes(join.from_column)
      && forJoin(join.to_table).manualColumns.includes(join.to_column);
  }

  return { forBinding, forJoin, forScope, standardPaths: (join) => standardJoinPaths(join, bindings, hasColumn),
    canJoinAll };
}
