import { page, type PageContext } from './page';
import { activatePermission } from '../features/ontology/mapping/types';

export const dataRoutes = {
  sources: page(() => import('../features/ingestion/extract-and-load/ExtractAndLoad'))((m) => m.ExtractAndLoad,
    (ctx: PageContext) => ({ api: ctx.api, signal: ctx.signal, profile: ctx.profile, workspace: ctx.workspace, token: ctx.token, logout: ctx.logout })),
  quality: page(() => import('../features/ingestion/quality-and-gap/QualityAndGap'))((m) => m.QualityAndGap,
    (ctx: PageContext) => ({ api: ctx.api, signal: ctx.signal, profile: ctx.profile, workspace: ctx.workspace, token: ctx.token, logout: ctx.logout })),
  mapping: page(() => import('../features/ontology/open/OpenOntologyPage'))((m) => m.OpenOntologyPage,
    (ctx: PageContext) => ({ api: ctx.api, hasWorkspace: Boolean(ctx.workspace), canEdit: ctx.profile.is_fde_admin,
      canReadObjects: ctx.allows('ontology:object:read'), canActivateMapping: ctx.allows(activatePermission) })),
  forms: page(() => import('../features/ontology/open/FormsPage'))((m) => m.FormsPage,
    (ctx: PageContext) => ({ api: ctx.api, hasWorkspace: Boolean(ctx.workspace), canSubmit: ctx.allows('ontology:form:submit') })),
  rulings: page(() => import('../features/ontology/open/MetricsPage'))((m) => m.MetricsPage,
    (ctx: PageContext) => ({ api: ctx.api, profile: ctx.profile, hasWorkspace: Boolean(ctx.workspace) })),
};

export const governanceRoutes = {
  settings: page(() => import('../features/system/SystemSettings'))((m) => m.SystemSettings,
    (ctx: PageContext) => ({ api: ctx.api, workspace: ctx.workspace })),
  checklist: page(() => import('../features/fde-checklist/ChecklistPage'))((m) => m.ChecklistPage,
    (ctx: PageContext) => ({ api: ctx.api, transfer: ctx.attachmentTransfer, workspace: ctx.workspace })),
  archive: page(() => import('../features/fde-checklist/ArchivePage'))((m) => m.ArchivePage,
    (ctx: PageContext) => ({ api: ctx.api, transfer: ctx.attachmentTransfer, workspace: ctx.workspace })),
  drafts: page(() => import('../features/mcp-services/fde-governance/FdeGovernance'))((m) => m.FdeGovernance,
    (ctx: PageContext) => ({ api: ctx.api, workspace: ctx.workspace, wrongWorkspace: ctx.wrongWorkspace })),
};
