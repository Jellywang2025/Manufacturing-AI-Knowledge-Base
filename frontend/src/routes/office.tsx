import { page, type PageContext } from './page';
import { reportRead } from '../features/analytics/reports/api';
import { inboxPermissions } from '../features/harness/api';
import { rulesRead } from '../features/rule-assets/api';
import { createQuestionStream } from '../features/knowledge/chat/question-stream';

export const loadIm = () => import('../features/im');
export const loadRuleAssets = () => import('../features/rule-assets');

export const officeRoutes = {
  im: page(loadIm)((m) => m.ImPage, (context: PageContext) => ({ context })),
  ruleAssets: page(loadRuleAssets)((m) => m.RuleAssetsPage, (context: PageContext) => ({ context })),
  reports: page(() => import('../features/analytics/reports/ReportsPage'))((m) => m.ReportsPage,
    (ctx: PageContext) => ({
      api: ctx.api, transfer: ctx.libraryTransfer, download: ctx.reportDownload,
      available: Boolean(ctx.workspace), canRead: ctx.allows(reportRead),
    })),
  organization: page(() => import('../features/system/Organization'))((m) => m.Organization,
    (ctx: PageContext) => ({
      api: ctx.api, profile: ctx.profile, workspace: ctx.workspace, workspaces: ctx.workspaces,
      onWorkspaceCreated: ctx.onWorkspaceCreated,
    })),
  library: page(() => import('../features/knowledge/library/Library'))((m) => m.Library,
    (ctx: PageContext) => ({
      api: ctx.api, signal: ctx.signal, profile: ctx.profile, workspace: ctx.workspace, token: ctx.token, logout: ctx.logout,
    })),
  contracts: page(() => import('../features/knowledge/contracts/ContractLedger'))((m) => m.ContractLedger,
    (ctx: PageContext) => ({ api: ctx.api, transfer: ctx.libraryTransfer, workspaceId: ctx.workspace?.id })),
  chat: page(() => import('../features/knowledge/chat/KnowledgeChat'))((m) => m.KnowledgeChat,
    (ctx: PageContext) => ({
      api: ctx.api, transfer: ctx.libraryTransfer, hasWorkspace: Boolean(ctx.workspace), canRead: ctx.allows('knowledge:read'),
      canUseInbox: !ctx.wrongWorkspace && inboxPermissions.some(ctx.allows),
      canUseGuides: !ctx.wrongWorkspace && ctx.allows(rulesRead),
      workspaceId: ctx.workspace?.id,
      canExplore: !ctx.wrongWorkspace && !ctx.profile.is_fde_admin && ctx.allows('exploration:read'),
      canSaveExploration: !ctx.wrongWorkspace && ctx.allows('exploration:save'),
      canRegisterGap: !ctx.wrongWorkspace && ctx.allows('ingestion:gap:write'),
      stream: createQuestionStream(ctx.token, ctx.workspace?.id, ctx.logout, ctx.signal),
    })),
};
