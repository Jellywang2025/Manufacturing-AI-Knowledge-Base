import { page, type PageContext } from './page';
import { configureOverview, readOverview } from '../features/analytics/api';
import { playbookRead, receivablesRead } from '../features/analytics/playbook/api';
import { reportRead } from '../features/analytics/reports/api';
import { publishPermission } from '../features/mcp-services/api';

export const businessRoutes = {
  overview: page(() => import('../features/analytics/overview/OverviewPage'))((m) => m.OverviewPage,
    (ctx: PageContext) => ({
      api: ctx.api, signal: ctx.signal, token: ctx.token, workspaceId: ctx.workspace?.id ?? null, logout: ctx.logout,
      canRead: ctx.allows(readOverview), canConfigure: ctx.allows(configureOverview),
    })),
  playbook: page(() => import('../features/analytics/playbook/PlaybookPage'))((m) => m.PlaybookPage,
    (ctx: PageContext) => ({
      api: ctx.api, transfer: ctx.libraryTransfer, available: Boolean(ctx.workspace),
      canRead: ctx.allows(playbookRead), canReadReceivables: ctx.allows(receivablesRead), canSave: ctx.allows(reportRead),
    })),
  mcp: page(() => import('../features/mcp-services/readiness/McpPublication'))((m) => m.McpPublication,
    (ctx: PageContext) => ({
      api: ctx.api, hasWorkspace: Boolean(ctx.workspace), canPublish: ctx.allows(publishPermission),
      canAudit: ctx.allows('system:audit:read'), canManageTokens: ctx.profile.is_fde_admin,
    })),
};
