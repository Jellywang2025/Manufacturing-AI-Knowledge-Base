import { PageContainer, ProLayout, type MenuDataItem } from '@ant-design/pro-components';
import { useQueryClient } from '@tanstack/react-query';
import { Drawer, Spin } from 'antd';
import { Suspense, useState, useSyncExternalStore } from 'react';
import { Link, Outlet, useLocation } from 'react-router-dom';
import { BrowserSearchProvider } from '../lib/use-optional-search';
import { RefreshPageContext } from '../lib/page-refresh';
import { useWorkbenchNavigation } from '../lib/workbench-navigation';
import { PageBoundary } from '../components/PageResult';
import { assistantIcon as AssistantIcon, assistantRoute, groupOf, menuAllows, routeAt, visibleNavigation } from '../routes/registry';
import type { PageContext } from '../routes/page';
import { refreshWorkbenchNotifications } from './Notifications';
import { WorkbenchActions, WorkbenchBrand } from './WorkbenchActions';
import { WorkspacePicker } from './WorkspaceTools';
import { WorkbenchTabs } from './WorkbenchTabs';

const collapseKey = 'makb.sider.collapsed';
const narrowQuery = '(width < 860px)';
const compactQuery = '(width < 1180px)';

function useViewport(query: string) {
  return useSyncExternalStore(
    (notify) => {
      const media = window.matchMedia(query);
      media.addEventListener('change', notify);
      return () => media.removeEventListener('change', notify);
    },
    () => window.matchMedia(query).matches,
  );
}

export function Workbench({ context, home, onWorkspace }: {
  context: PageContext; home: string; onWorkspace: (id: number) => void;
}) {
  const { profile } = context;
  const queries = useQueryClient();
  const { run } = useWorkbenchNavigation();
  const location = useLocation();
  const narrow = useViewport(narrowQuery);
  const compact = useViewport(compactQuery);
  const [preferred, setPreferred] = useState(() => localStorage.getItem(collapseKey) === '1');
  const [mobileOpen, setMobileOpen] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const collapsed = !narrow && (compact || preferred);
  const current = routeAt(location.pathname);
  const currentVisible = current && menuAllows(current, profile);
  const group = currentVisible && groupOf(current.path);
  const menu: MenuDataItem[] = visibleNavigation(profile).map((item) => ({
    path: item.path, name: item.name, icon: <item.icon size={16} />, className: item.fde ? 'workbench-fde-menu' : undefined,
    children: item.routes.map((route) => ({ path: route.path, name: route.name })),
  }));
  if (menuAllows(assistantRoute, profile)) {
    menu.unshift({ path: assistantRoute.path, name: assistantRoute.name, icon: <AssistantIcon size={16} /> });
  }
  const crumbs = currentVisible ? [
    ...(group ? [{ title: group.name }] : []), { title: current.name },
    ...(current.path !== location.pathname ? [{ title: '详情' }] : []),
  ] : [];
  const reload = () => {
    setRefresh((value) => value + 1);
    void refreshWorkbenchNotifications(queries, context);
  };

  function toggleNavigation() {
    if (narrow) {
      setMobileOpen((open) => !open);
    } else if (!compact) {
      localStorage.setItem(collapseKey, preferred ? '0' : '1');
      setPreferred(!preferred);
    }
  }

  return <>
    <a className="skip-link" href="#workbench-content">跳转到主内容</a>
    <ProLayout className="manufacturing-layout" layout="mix" title="" logo={false} locale="zh-CN" disableMobile
      breakpoint={false} siderWidth={220} collapsed={collapsed} splitMenus={false} menuHeaderRender={false}
      collapsedButtonRender={false} menu={{ defaultOpenAll: true }} location={{ pathname: current?.path ?? location.pathname }}
      route={{ path: '/', routes: menu }} selectedKeys={currentVisible ? [current.path] : []}
      token={{
        bgLayout: '#F6F8FA',
        header: { heightLayoutHeader: 52, colorBgHeader: '#FFFFFF' },
        sider: { colorMenuBackground: '#FAFBFD', colorTextMenu: '#475569',
          colorTextMenuSelected: '#1D4ED8', colorBgMenuItemSelected: '#EFF6FF' },
      }}
      menuRender={(_, dom) => narrow ? <Drawer title="工作台导航" placement="left" width={220}
        open={mobileOpen} onClose={() => setMobileOpen(false)} styles={{ body: { padding: 0 } }}>
        {dom}
      </Drawer> : dom}
      menuContentRender={(_, dom) => <nav aria-label="工作台导航">{dom}</nav>}
      menuItemRender={(item, defaultDom) => <Link to={item.path!} className="workbench-menu-link" aria-current={current?.path === item.path ? 'page' : undefined}
        onClick={() => setMobileOpen(false)}>{defaultDom}</Link>}
      contentStyle={{ padding: 0 }}
      headerTitleRender={() => <WorkbenchBrand narrow={narrow} compact={compact} collapsed={narrow ? !mobileOpen : collapsed} toggle={toggleNavigation} />}
      headerContentRender={() => <WorkspacePicker context={context} onChange={onWorkspace} />}
      actionsRender={() => [<Suspense key="account" fallback={<Spin size="small" />}><WorkbenchActions context={context} /></Suspense>]}
      ErrorBoundary={false}>
      <WorkbenchTabs home={home} profile={profile} reload={reload} wrongWorkspace={context.wrongWorkspace} />
      <div id="workbench-content" className="main-content" tabIndex={-1}>
        <PageContainer title={false} breadcrumb={{ items: crumbs }}>
          <PageBoundary key={`${location.pathname}:${refresh}`} home={home} retry={reload}>
            <Suspense fallback={<Spin aria-label="正在加载页面" />}><RefreshPageContext.Provider value={() => run(reload)}><BrowserSearchProvider><Outlet /></BrowserSearchProvider></RefreshPageContext.Provider></Suspense>
          </PageBoundary>
        </PageContainer>
      </div>
    </ProLayout>
  </>;
}
