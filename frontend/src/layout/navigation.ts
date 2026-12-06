import { BarChart3, BookOpen, Database, ShieldCheck, Workflow, type LucideIcon } from 'lucide-react';

type NavigationLink = { to: string; label: string; empty?: string; adminOnly?: boolean };
type NavigationGroup = { title: string; icon: LucideIcon; adminOnly?: boolean; links: NavigationLink[] };

export const paths = {
  overview: '/analysis/overview', organization: '/system/organization', settings: '/system/settings',
  playbook: '/analysis/otc', reports: '/analysis/reports',
  fdeChecklist: '/fde/checklists', fdeArchive: '/fde/archive',
  sources: '/data/sources', dataSources: '/data/sources', dataQuality: '/data/quality', dataMapping: '/data/mapping',
  dataMetrics: '/data/metrics', mcpServices: '/services/mcp', library: '/knowledge/library',
  fdeGovernance: '/services/mcp/fde',
  knowledgeChat: '/knowledge/chat', contracts: '/knowledge/contracts',
};

const navigation: NavigationGroup[] = [
  { title: '经营分析', icon: BarChart3, links: [
    { to: paths.overview, label: '经营预警概览' },
    { to: paths.playbook, label: 'OTC 场景分析' },
    { to: paths.reports, label: '分析报告库' },
  ] },
  { title: '文档知识', icon: BookOpen, links: [
    { to: paths.knowledgeChat, label: '知识空间问答' },
    { to: paths.library, label: '企业资料库' },
    { to: paths.contracts, label: '合同台账' },
  ] },
  { title: '数据与本体', icon: Database, links: [
    { to: paths.sources, label: '数据源与落仓' },
    { to: paths.dataQuality, label: '体检与 Data Gap' },
    { to: paths.dataMapping, label: '对象与表映射' },
    { to: paths.dataMetrics, label: '指标口径裁决' },
  ] },
  { title: '服务与权限', icon: ShieldCheck, links: [
    { to: paths.mcpServices, label: 'MCP 服务发布' },
    { to: paths.organization, label: '组织与权限' },
    { to: paths.settings, label: '系统设置', adminOnly: true },
  ] },
  { title: 'FDE 入企治理', icon: Workflow, adminOnly: true, links: [
    { to: paths.fdeChecklist, label: '入企里程碑核对表' },
    { to: paths.fdeArchive, label: '内部过程档案' },
    { to: paths.fdeGovernance, label: '治理令牌与待确认草案' },
  ] },
];

export function visibleNavigation(isAdmin: boolean, showMapping = isAdmin, showRulings = isAdmin): NavigationGroup[] {
  return navigation.filter((group) => !group.adminOnly || isAdmin).map((group) => ({
    ...group, links: group.links.filter((link) =>
      (!link.adminOnly || isAdmin) && (![paths.dataMapping, paths.contracts].includes(link.to) || showMapping)
      && (link.to !== paths.dataMetrics || showRulings)),
  }));
}
