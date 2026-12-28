import { generatePath } from 'react-router-dom';
import { readOverview } from '../../features/analytics/api';
import { scopedBusinessLink } from '../../features/analytics/playbook/analysis-target';
import { contractQuery } from '../../features/knowledge/contracts/api';
import type { PageContext } from '../../routes/page';
import { findMenu, pageAllows, paths, routeAt } from '../../routes/registry';

type BusinessKind = 'order' | 'contract' | 'document';
export type SearchReply = { items: { kind: BusinessKind; id: string; label: string }[] };
export type SearchResult = { key: string; label: string; group: string; to: string };

export function scopeLink(path: string, context: PageContext, query = new URLSearchParams()) {
  return scopedBusinessLink(path, query, context.workspace?.id);
}

export function canSearchBusiness({ allows, profile }: PageContext) {
  const contracts = routeAt(paths.contracts);
  return allows(readOverview) || allows('knowledge:read') || Boolean(contracts && pageAllows(contracts, profile));
}

export function searchResults(context: PageContext, keyword: string, reply?: SearchReply): SearchResult[] {
  if (!keyword || context.wrongWorkspace || context.signal.aborted) return [];
  const results = new Map<string, SearchResult>();
  for (const item of reply?.items ?? []) {
    const key = `${item.kind}:${item.id}`;
    if (item.kind === 'order' && context.allows(readOverview)) {
      const query = new URLSearchParams({ sales_order_no: item.id });
      results.set(key, { key, label: item.label, group: '订单', to: scopeLink(paths.overview, context, query) });
    } else if (item.kind === 'contract') {
      const route = routeAt(paths.contracts);
      if (route && pageAllows(route, context.profile)) {
        const query = new URLSearchParams(contractQuery(item.label, item.id));
        results.set(key, { key, label: item.label, group: '合同', to: scopeLink(paths.contracts, context, query) });
      }
    } else if (item.kind === 'document' && context.allows('knowledge:read') && /^\d+$/.test(item.id)) {
      const path = generatePath(`${paths.library}/:documentId`, { documentId: item.id });
      results.set(key, { key, label: item.label, group: '资料', to: scopeLink(path, context) });
    }
  }
  for (const page of findMenu(context.profile, keyword)) {
    const key = `menu:${page.path}`;
    const to = page.workspaceLink && context.profile.is_fde_admin ? scopeLink(page.path, context) : page.path;
    results.set(key, { key, label: page.name, group: '页面', to });
  }
  return [...results.values()];
}
