import { Alert, Spin, Tabs } from 'antd';
import { lazy, Suspense, type ComponentType } from 'react';
import type { AuditCategory } from '../features/history/api';
import { availableHistory, type Kind } from '../features/history/catalog';
import { useOptionalSearch } from '../lib/use-optional-search';
import type { PageContext } from './page';

type Props = { context: PageContext };
const LazyPanel = lazy(async () => ({ default: (await import('../features/history/HistoryPage')).HistoryArea }));
export const HistoryRoute = lazy(async () => ({ default: (await import('../features/history/HistoryPage')).HistoryPage }));

export function withHistory(Page: ComponentType<Props>, pool: Kind[], auditCategory?: AuditCategory) {
  return function ModuleHistory({ context }: Props) {
    const [search, update] = useOptionalSearch();
    const panel = search.get('history.panel') === '1';
    const restore = search.has('history.restore');
    const requested = search.get('workspace');
    if ((panel || restore) && requested !== null && String(context.workspace?.id) !== requested) {
      return <Alert type="warning" showIcon message="403 · 无法访问链接指定的企业工作空间" />;
    }
    if (!context.workspace || !availableHistory(context.profile, pool).length) {
      return panel ? <Alert type="warning" showIcon message="403 · 当前账号无法进入此历史台账" /> : <Page context={context} />;
    }
    return <Tabs className="history-module-tabs" activeKey={panel ? 'history' : 'current'}
      onChange={(tab) => update('history.panel', tab === 'history' ? '1' : undefined)}
      items={[
        { key: 'current', label: '当前业务', children: <Page context={context} /> },
        { key: 'history', label: '历史记录', destroyOnHidden: true, children: <Suspense fallback={<Spin aria-label="正在加载历史" />}>
          <LazyPanel context={context} pool={pool} auditCategory={auditCategory} />
        </Suspense> },
      ]} />;
  };
}
