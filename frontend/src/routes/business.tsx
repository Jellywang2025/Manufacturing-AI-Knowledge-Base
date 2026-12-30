import { page, type PageContext } from './page';
import { Suspense } from 'react';
import { pageAllows, paths, routeAt } from './registry';
import { configureOverview, readOverview, supplementOverview } from '../features/analytics/api';
import { playbookRead, receivablesRead } from '../features/analytics/playbook/api';
import { scopedBusinessLink } from '../features/analytics/playbook/analysis-target';
import { reportRead } from '../features/analytics/reports/api';
import { publishPermission, type RepairCode } from '../features/mcp-services/api';

function canOpen(ctx: PageContext, pathname: string) {
  const route = routeAt(pathname);
  return Boolean(ctx.workspace && !ctx.wrongWorkspace && route && pageAllows(route, ctx.profile));
}

function nextStep(ctx: PageContext, to: string, label: string) {
  if (!canOpen(ctx, to)) return undefined;
  return { to: routeAt(to)?.workspaceLink ? scopedBusinessLink(to, new URLSearchParams(), ctx.workspace?.id) : to, label };
}

function authorityKey(ctx: PageContext) {
  const { profile, workspace } = ctx;
  return JSON.stringify([profile.user_id, workspace?.id, profile.is_fde_admin, profile.data_scope,
    profile.dept_id, profile.dept_descendants, profile.role_ids, profile.permissions]);
}

function gapRepair(ctx: PageContext) {
  const workspace = ctx.workspace?.id;
  if (workspace == null || !canOpen(ctx, paths.dataQuality)) return undefined;
  const canRead = ctx.allows('ingestion:gap:read');
  const canReview = canRead || ctx.allows('ingestion:quality:read') || ctx.allows('ingestion:gap:write');
  return (code: RepairCode, target: { gapId: number } | { repairRef: string }, name: string) => {
    if ('gapId' in target ? !canRead : !canReview) return undefined;
    const query = new URLSearchParams({ section: 'gaps', gapStatus: 'open', repairCode: code });
    if ('gapId' in target) query.set('gapId', String(target.gapId));
    else query.set('repairRef', target.repairRef);
    return { to: scopedBusinessLink(paths.dataQuality, query, workspace), label: '去修复 · ' + name };
  };
}

export const loadInbox = () => import('../features/harness');
export const loadExternalActions = () => import('../features/external-actions');
export const loadMargin = () => import('../features/margin');
const InboxPanel = page(loadInbox)((m) => m.InboxPanel, (context: PageContext) => ({ context }));

export const businessRoutes = {
  margin: page(loadMargin)((m) => m.MarginPage, (context: PageContext) => ({ context })),
  externalActions: page(loadExternalActions)((m) => m.ExternalActionsPage, (context: PageContext) => ({ context })),
  inbox: page(loadInbox)((m) => m.InboxPage, (context: PageContext) => ({ context })),
  commitments: page(() => import('../features/otc'))((m) => m.CommitmentsPage,
    (context: PageContext) => ({ context })),
  overview: page(() => import('../features/analytics/overview/OverviewPage'))((m) => m.OverviewPage,
    (ctx: PageContext) => ({
      api: ctx.api, signal: ctx.signal, token: ctx.token, workspaceId: ctx.workspace?.id ?? null, logout: ctx.logout,
      canRead: ctx.allows(readOverview), canConfigure: ctx.allows(configureOverview), isFde: ctx.profile.is_fde_admin,
      authorityKey: authorityKey(ctx),
      inbox: canOpen(ctx, paths.inbox) && <Suspense fallback={null}>
        <InboxPanel key={authorityKey(ctx)} context={ctx} />
      </Suspense>,
      canAnalyze: canOpen(ctx, paths.playbook),
      canAnalyzeReceivables: canOpen(ctx, paths.playbook) && ctx.allows(receivablesRead),
      canPreviewContract: canOpen(ctx, paths.contracts) && ctx.allows('knowledge:read'),
      canSupplement: ctx.allows(supplementOverview),
      configureMapping: nextStep(ctx, paths.dataMapping, '配置对象与表映射'),
    })),
  playbook: page(() => import('../features/analytics/playbook/PlaybookPage'))((m) => m.PlaybookPage,
    (ctx: PageContext) => ({
      api: ctx.api, signal: ctx.signal, transfer: ctx.libraryTransfer, available: Boolean(ctx.workspace),
      workspaceId: ctx.workspace?.id, isFde: ctx.profile.is_fde_admin, canVerifyContracts: canOpen(ctx, paths.contracts),
      canRead: ctx.allows(playbookRead), canReadReceivables: ctx.allows(receivablesRead),
      canSave: canOpen(ctx, paths.reports) && ctx.allows(reportRead), authorityKey: authorityKey(ctx),
      configure: {
        mapping: nextStep(ctx, paths.dataMapping, '配置对象与表映射'),
        ruling: nextStep(ctx, paths.dataMetrics, '配置指标口径裁决'),
        sources: nextStep(ctx, paths.sources, '查看数据源与落仓'),
      },
    })),
  mcp: page(() => import('../features/mcp-services/readiness/McpPublication'))((m) => m.McpPublication,
    (ctx: PageContext) => ({
      api: ctx.api, hasWorkspace: Boolean(ctx.workspace), canPublish: ctx.allows(publishPermission),
      canAudit: ctx.allows('system:audit:read'), canManageTokens: ctx.profile.is_fde_admin, authorityKey: authorityKey(ctx),
      repair: {
        mapping: nextStep(ctx, paths.dataMapping, '去修复'),
        ruling: nextStep(ctx, paths.dataMetrics, '去修复'),
        gap: gapRepair(ctx),
      },
    })),
};
