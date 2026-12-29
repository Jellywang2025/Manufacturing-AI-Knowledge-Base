import { Alert, Button, Spin, Tabs } from 'antd';
import { Activity, lazy, Suspense, useCallback, useLayoutEffect, useRef, type ComponentType } from 'react';
import { historyQuery, historyTargetDenied, historyWorkspaceAddress, readHistoryRestore, type AuditCategory } from '../features/history/api';
import { availableHistory, type Kind } from '../features/history/catalog';
import { HistoryBusinessActive } from '../features/history/use-history-recheck';
import { useOptionalSearch } from '../lib/use-optional-search';
import type { PageContext } from './page';

type Props = { context: PageContext };
export const loadHistory = () => import('../features/history/HistoryPage');
const LazyPanel = lazy(async () => ({ default: (await loadHistory()).HistoryArea }));
export const HistoryRoute = lazy(async () => ({ default: (await loadHistory()).HistoryPage }));

export function withHistory(Page: ComponentType<Props>, pool: Kind[], auditCategory?: AuditCategory) {
  return function ModuleHistory({ context }: Props) {
    const [search, update, write] = useOptionalSearch();
    const panelKey = historyQuery('panel');
    const panelValues = search.getAll(panelKey);
    const requestedHistory = panelValues.includes('1');
    const panel = panelValues.length === 1 && requestedHistory;
    const invalidPanel = panelValues.length > 0 && !panel;
    const scope = historyWorkspaceAddress(search, context);
    const available = availableHistory(context.profile, pool);
    const canView = Boolean(context.workspace && available.length);
    const deniedHistory = requestedHistory && (!canView || (invalidPanel && historyTargetDenied(search, available)));
    const restore = readHistoryRestore(search);
    const wrongRestoreModule = restore.requested && !pool.includes('mapping_version');
    const invalidAddress = invalidPanel || scope.invalid || wrongRestoreModule;
    const viewActive = !scope.denied && !deniedHistory && !invalidAddress;
    const currentBusiness = useRef(false);
    const committedPanel = useRef<boolean | undefined>(undefined);
    const isCurrentBusiness = useCallback(() => currentBusiness.current, []);
    useLayoutEffect(() => {
      if (viewActive) committedPanel.current = panel;
      else if (scope.denied || deniedHistory) committedPanel.current = undefined;
      currentBusiness.current = viewActive && !panel;
      return () => { currentBusiness.current = false; };
    }, [panel, viewActive, scope.denied, deniedHistory]);
    if (scope.denied) {
      return <Alert type="warning" showIcon message="403 · 无法访问链接指定的企业工作空间" />;
    }
    if (deniedHistory) {
      return <Alert type="warning" showIcon message="403 · 当前账号无法进入此历史台账" />;
    }
    const current = <HistoryBusinessActive.Provider value={isCurrentBusiness}>
      <Page context={context} />
    </HistoryBusinessActive.Provider>;

    function resetAddress() {
      const next = new URLSearchParams(search);
      if (invalidPanel) next.delete(panelKey);
      if (scope.invalid) next.delete('workspace');
      if (wrongRestoreModule) {
        next.delete(historyQuery('restore'));
        next.delete(historyQuery('restorePeer'));
      }
      write(next);
    }

    // 只保留已打开工作台的本地草稿，隐藏时清理其请求。非法首访不创建业务或历史组件。
    return <>
      <Activity mode={invalidAddress ? 'hidden' : 'visible'}>
        {(viewActive || committedPanel.current !== undefined) && (canView
          ? <Tabs className="history-module-tabs" activeKey={(viewActive ? panel : committedPanel.current) ? 'history' : 'current'}
            onChange={(tab) => {
              if (tab === 'history') currentBusiness.current = false;
              update(panelKey, tab === 'history' ? '1' : undefined);
            }}
            items={[
              { key: 'current', label: '当前业务', children: current },
              { key: 'history', label: '历史记录', destroyOnHidden: true, children: viewActive
                ? <Suspense fallback={<Spin aria-label="正在加载历史" />}>
                  <LazyPanel context={context} pool={pool} auditCategory={auditCategory} />
                </Suspense> : null },
            ]} />
          : current)}
      </Activity>
      {invalidAddress && <Alert type="error" showIcon
        message="历史页签参数无效"
        description="请核对页签、工作空间和恢复链接，或重置地址。"
        action={<Button onClick={resetAddress}>重置历史页签</Button>} />}
    </>;
  };
}
