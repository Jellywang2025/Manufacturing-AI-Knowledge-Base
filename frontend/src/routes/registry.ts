import { BarChart3, BookOpen, Database, MessageCircle, ShieldCheck, Workflow, type LucideIcon } from 'lucide-react';
import type { ComponentType } from 'react';
import { matchPath } from 'react-router-dom';
import { readOverview } from '../features/analytics/api';
import { playbookRead } from '../features/analytics/playbook/api';
import { reportRead } from '../features/analytics/reports/api';
import { inboxPermissions } from '../features/harness/api';
import { historyAllowed, historyPermissions } from '../features/history/catalog';
import { publishPermission } from '../features/mcp-services/api';
import { canReadMapping } from '../features/ontology/mapping/types';
import { canReadRulings } from '../features/ontology/rulings/types';
import { claimRead, deliveryRead } from '../features/otc/api';
import { rulesRead } from '../features/rule-assets/api';
import type { Profile } from '../features/system/types';
import { businessRoutes, loadExternalActions, loadInbox, loadMargin } from './business';
import { dataRoutes, governanceRoutes } from './data';
import { HistoryRoute, loadHistory, withHistory } from './history';
import { loadIm, loadRuleAssets, officeRoutes } from './office';
import type { PageContext } from './page';

export const paths = {
  overview: '/analysis/overview', organization: '/system/organization', settings: '/system/settings',
  playbook: '/analysis/otc', reports: '/analysis/reports', history: '/history',
  commitments: '/analysis/commitments',
  inbox: '/business/inbox', ruleAssets: '/knowledge/rule-assets', im: '/system/im',
  externalActions: '/business/external-actions', margin: '/business/margin',
  fdeChecklist: '/fde/checklists', fdeArchive: '/fde/archive',
  sources: '/data/sources', dataSources: '/data/sources', dataQuality: '/data/quality', dataMapping: '/data/mapping',
  dataMetrics: '/data/metrics', dataForms: '/data/forms', mcpServices: '/services/mcp', library: '/knowledge/library',
  fdeGovernance: '/services/mcp/fde', knowledgeChat: '/knowledge/chat', contracts: '/knowledge/contracts',
};

export type WorkbenchRoute = {
  path: string;
  pattern?: string;
  name: string;
  Page: ComponentType<{ context: PageContext }>;
  preload?: () => Promise<unknown>;
  permissions?: readonly string[];
  enterpriseOnly?: boolean;
  authorize?: (profile: Profile) => boolean;
  workspaceLink?: boolean;
};

type Group = { path: string; name: string; icon: LucideIcon; fde?: boolean; routes: WorkbenchRoute[] };

export const assistantRoute: WorkbenchRoute = {
  path: paths.knowledgeChat, name: '统一智能对话助手', Page: withHistory(officeRoutes.chat, ['question', 'exploration_asset']),
  permissions: ['knowledge:read', 'exploration:read', ...inboxPermissions],
};

export const assistantIcon = MessageCircle;

const groups: Group[] = [
  { path: 'business', name: '业务中心', icon: BarChart3, routes: [
    { path: paths.overview, name: '经营预警概览', Page: withHistory(businessRoutes.overview, ['settlement_revision']),
      permissions: [readOverview], workspaceLink: true },
    { path: paths.inbox, name: '待我拍板', preload: loadInbox, Page: withHistory(businessRoutes.inbox,
      ['harness_proposal', 'rule_rule_event', 'rule_guide_event']), permissions: inboxPermissions, workspaceLink: true },
    { path: paths.playbook, name: 'OTC 场景分析', Page: businessRoutes.playbook, permissions: [playbookRead], workspaceLink: true },
    { path: paths.margin, name: '订单毛利', preload: loadMargin,
      Page: withHistory(businessRoutes.margin, ['margin_change']), permissions: ['margin:read'],
      enterpriseOnly: true, workspaceLink: true },
    { path: paths.externalActions, name: '外部动作', preload: loadExternalActions,
      Page: withHistory(businessRoutes.externalActions,
        ['external_run', 'external_run_event', 'external_connector', 'external_control']),
      permissions: ['external:read'], workspaceLink: true },
    { path: paths.commitments, name: '对外交付承诺与第三方代付认领', Page: withHistory(businessRoutes.commitments,
      ['otc_commitment_reschedule', 'otc_commitment_event', 'otc_bank_claim', 'otc_receipt_event']),
      permissions: [deliveryRead, claimRead], workspaceLink: true },
    { path: paths.reports, name: '分析报告库', Page: withHistory(officeRoutes.reports, ['report', 'report_share']),
      permissions: [reportRead], workspaceLink: true },
  ] },
  { path: 'knowledge', name: '知识中心', icon: BookOpen, routes: [
    { path: paths.ruleAssets, name: '规则与场景指导书', preload: loadRuleAssets, Page: withHistory(officeRoutes.ruleAssets,
      ['rule_rule_version', 'rule_guide_version', 'rule_rule_event', 'rule_guide_event', 'rule_exception', 'rule_exception_revoked']),
      permissions: [rulesRead], workspaceLink: true },
    { path: paths.library, pattern: paths.library + '/:documentId?', name: '企业资料库', Page: withHistory(officeRoutes.library, ['ocr_calibration']),
      permissions: ['knowledge:read', 'knowledge:manage', 'knowledge:upload'], workspaceLink: true },
    { path: paths.contracts, name: '合同台账', Page: withHistory(officeRoutes.contracts, ['contract']),
      permissions: ['ontology:mapping:read'], authorize: canReadMapping, workspaceLink: true },
  ] },
  { path: 'data', name: '数据中心', icon: Database, routes: [
    { path: paths.sources, name: '数据源与落仓', Page: withHistory(dataRoutes.sources, ['batch']),
      permissions: ['ingestion:read', 'ingestion:upload', 'ingestion:datasource:create', 'ingestion:datasource:sync'], workspaceLink: true },
    { path: paths.dataQuality, name: '体检与 Data Gap', Page: withHistory(dataRoutes.quality, ['quality_check', 'data_gap_supplement']),
      permissions: ['ingestion:quality:read', 'ingestion:quality:run', 'ingestion:quality:export', 'ingestion:gap:read', 'ingestion:gap:write'], workspaceLink: true },
    { path: paths.dataMapping, name: '对象与表映射', Page: withHistory(dataRoutes.mapping, ['mapping_version', 'object_version']),
      permissions: ['ontology:mapping:read'], authorize: canReadMapping, workspaceLink: true },
    { path: paths.dataMetrics, name: '指标口径裁决', Page: withHistory(dataRoutes.rulings,
      ['ruling_card', 'ruling_version', 'metric_card', 'metric_spec', 'metric_version', 'metric_snapshot']),
      permissions: ['ontology:ruling:read'], authorize: canReadRulings, workspaceLink: true },
    { path: paths.dataForms, name: '业务对象补录', Page: withHistory(dataRoutes.forms, ['form_entry']),
      permissions: ['ontology:object:read'], workspaceLink: true },
  ] },
  { path: 'access', name: '开放与权限', icon: ShieldCheck, routes: [
    { path: paths.mcpServices, name: 'MCP 服务发布', Page: withHistory(businessRoutes.mcp, ['audit'], 'enterprise_mcp_calls'),
      permissions: [publishPermission, 'system:audit:read'] },
    { path: paths.organization, name: '组织与权限', Page: withHistory(officeRoutes.organization, ['audit']),
      permissions: ['system:dept:read', 'system:dept:create', 'system:role:read', 'system:user:read', 'system:audit:read'] },
    { path: paths.im, name: '办公平台与账号', preload: loadIm, Page: withHistory(officeRoutes.im,
      ['im_provider', 'im_sync', 'im_binding', 'im_delivery', 'im_receipt', 'im_replay', 'im_sandbox']),
      authorize: (profile) => profile.is_fde_admin, workspaceLink: true },
    { path: paths.history, name: '变更与追溯总览', preload: loadHistory, Page: HistoryRoute,
      permissions: historyPermissions, authorize: historyAllowed, workspaceLink: true },
    { path: paths.settings, name: '系统设置', Page: withHistory(governanceRoutes.settings, ['transfer_record']),
      workspaceLink: true },
  ] },
  { path: 'fde', name: 'FDE 入企治理', icon: Workflow, fde: true, routes: [
    { path: paths.fdeChecklist, name: '入企里程碑核对表', Page: governanceRoutes.checklist },
    { path: paths.fdeArchive, name: '内部过程档案', Page: governanceRoutes.archive },
    { path: paths.fdeGovernance, name: '治理令牌与待确认草案', Page: withHistory(governanceRoutes.drafts, ['governance_draft']),
      workspaceLink: true },
  ] },
];

export const registry = [assistantRoute, ...groups.flatMap((group) => group.routes)];

export function menuAllows(entry: WorkbenchRoute, profile: Profile) {
  if (entry.enterpriseOnly && profile.is_fde_admin) return false;
  return profile.is_fde_admin || entry.permissions?.some((permission) => profile.permissions?.includes(permission)) === true;
}

export function pageAllows(entry: WorkbenchRoute, profile: Profile) {
  return menuAllows(entry, profile) && (entry.authorize?.(profile) ?? true);
}

export function routeAt(pathname: string) {
  return registry.find((entry) => matchPath(entry.pattern ?? entry.path, pathname));
}

export function groupOf(path: string) {
  return groups.find((group) => group.routes.some((route) => route.path === path));
}

export function visibleNavigation(profile: Profile) {
  return groups
    .filter((group) => !group.fde || profile.is_fde_admin)
    .map((group) => ({ ...group, routes: group.routes.filter((entry) => menuAllows(entry, profile)) }))
    .filter((group) => group.routes.length > 0);
}

export function findMenu(profile: Profile, keyword: string) {
  const word = keyword.trim().toLocaleLowerCase();
  return registry.filter((entry) => menuAllows(entry, profile) && entry.name.toLocaleLowerCase().includes(word));
}

export function homeFor(profile: Profile) {
  if (profile.is_fde_admin) return paths.organization;
  const accessible = registry.filter((entry) => pageAllows(entry, profile));
  return accessible.find((entry) => entry !== assistantRoute)?.path ?? accessible[0]?.path ?? '/';
}
