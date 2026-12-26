import { Alert, Spin, Tabs } from 'antd';
import { lazy, Suspense, useCallback, useLayoutEffect, useRef, type ComponentType } from 'react';
import type { AuditCategory } from '../features/history/api';
import { availableHistory, type Kind } from '../features/history/catalog';
import { HistoryBusinessActive } from '../features/history/use-history-recheck';
import { useOptionalSearch } from '../lib/use-optional-search';
import type { PageContext } from './page';

type Props = { context: PageContext };
const LazyPanel = lazy(async () => ({ default: (await import('../features/history/HistoryPage')).HistoryArea }));
export const HistoryRoute = lazy(async () => ({ default: (await import('../features/history/HistoryPage')).HistoryPage }));

export function withHistory(Page: ComponentType<Props>, pool: Kind[], auditCategory?: AuditCategory) {
  return function ModuleHistory({ context }: Props) {
    const [search, update] = useOptionalSearch();
    const panel = search.get('history.panel') === '1';
    const currentBusiness = useRef(false);
    const isCurrentBusiness = useCallback(() => currentBusiness.current, []);
    useLayoutEffect(() => {
      currentBusiness.current = !panel;
      return () => { currentBusiness.current = false; };
    }, [panel]);
    const current = <HistoryBusinessActive.Provider value={isCurrentBusiness}>
      <Page context={context} />
    </HistoryBusinessActive.Provider>;
    const restore = search.has('history.restore');
    const requested = search.get('workspace');
    if ((panel || restore) && requested !== null && String(context.workspace?.id) !== requested) {
      return <Alert type="warning" showIcon message="403 · 无法访问链接指定的企业工作空间" />;
    }
    if (!context.workspace || !availableHistory(context.profile, pool).length) {
      return panel ? <Alert type="warning" showIcon message="403 · 当前账号无法进入此历史台账" /> : current;
    }
    return <Tabs className="history-module-tabs" activeKey={panel ? 'history' : 'current'}
      onChange={(tab) => {
        if (tab === 'history') currentBusiness.current = false;
        update('history.panel', tab === 'history' ? '1' : undefined);
      }}
      items={[
        { key: 'current', label: '当前业务', children: current },
        { key: 'history', label: '历史记录', destroyOnHidden: true, children: <Suspense fallback={<Spin aria-label="正在加载历史" />}>
          <LazyPanel context={context} pool={pool} auditCategory={auditCategory} />
        </Suspense> },
      ]} />;
  };
}
