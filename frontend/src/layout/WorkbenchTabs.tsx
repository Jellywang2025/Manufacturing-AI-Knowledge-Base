import { Button, Dropdown, Tabs } from 'antd';
import { Ellipsis } from 'lucide-react';
import { useLayoutEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { pageAllows, routeAt } from '../routes/registry';
import type { Profile } from '../features/system/types';
import { useWorkbenchNavigation } from '../lib/workbench-navigation';

type Tab = { key: string; label: string; url: string };
type Operation = 'refresh' | 'current' | 'others' | 'right' | 'all';

export function WorkbenchTabs({ home, profile, reload, wrongWorkspace }: {
  home: string; profile: Profile; reload: () => void; wrongWorkspace: boolean;
}) {
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  const { run } = useWorkbenchNavigation();
  const entry = routeAt(pathname);
  const current = !wrongWorkspace && entry && pageAllows(entry, profile)
    ? { key: entry.path, label: entry.name, url: pathname + search + hash } : undefined;
  const fixed: Tab = { key: home, label: routeAt(home)?.name ?? '首页', url: home };
  const [saved, setSaved] = useState<Tab[]>([]);
  const currentKey = current?.key;
  const currentLabel = current?.label;
  const currentUrl = current?.url;
  const existing = saved.filter((tab) => {
    const route = routeAt(tab.key);
    return route && pageAllows(route, profile);
  });
  const tabs = home === '/' ? existing : [existing.find((tab) => tab.key === home) ?? fixed, ...existing.filter((tab) => tab.key !== home)];
  if (current) {
    const index = tabs.findIndex((tab) => tab.key === current.key);
    if (index < 0) tabs.push(current); else tabs[index] = current;
  }

  useLayoutEffect(() => {
    if (!currentKey || !currentLabel || !currentUrl) return;
    setSaved((previous) => {
      const tab = { key: currentKey, label: currentLabel, url: currentUrl };
      if (!previous.some((item) => item.key === currentKey)) return [...previous, tab];
      return previous.map((item) => item.key === currentKey ? tab : item);
    });
  }, [currentKey, currentLabel, currentUrl]);

  useLayoutEffect(() => {
    setSaved((previous) => {
      const authorized = previous.filter((tab) => {
        const route = routeAt(tab.key);
        return route && pageAllows(route, profile);
      });
      return authorized.length === previous.length ? previous : authorized;
    });
  }, [profile]);

  function apply(operation: Operation, target: string) {
    const index = tabs.findIndex((item) => item.key === target);
    if (index < 0) return;
    if (operation === 'refresh') {
      run(() => {
        if (target !== currentKey) void navigate(tabs[index].url);
        reload();
      });
      return;
    }
    const kept = tabs.filter((item, position) => item.key === home
      || (operation === 'current' && item.key !== target)
      || (operation === 'others' && item.key === target)
      || (operation === 'right' && position <= index));
    if (currentKey && !kept.some((item) => item.key === currentKey)) {
      run(() => {
        setSaved(kept);
        void navigate(kept[Math.min(Math.max(index - 1, 0), kept.length - 1)]?.url ?? home, { replace: true });
      });
    } else setSaved(kept);
  }

  function tabMenu(target: string) {
    return {
      items: [
        { key: 'refresh', label: '刷新当前页' },
        { key: 'current', label: '关闭当前', disabled: target === home },
        { key: 'others', label: '关闭其他' },
        { key: 'right', label: '关闭右侧', disabled: target === tabs.at(-1)?.key },
        { key: 'all', label: '关闭全部' },
      ],
      onClick: ({ key }: { key: string }) => apply(key as Operation, target),
    };
  }

  if (!tabs.length) return null;
  return <Tabs aria-label="工作台页签" className="workbench-tabs" type="editable-card" hideAdd
    activeKey={currentKey ?? home}
    onChange={(key) => {
      const tab = tabs.find((item) => item.key === key);
      if (tab) navigate(tab.url);
    }}
    onEdit={(key, action) => { if (action === 'remove' && typeof key === 'string') apply('current', key); }}
    tabBarExtraContent={<Dropdown menu={tabMenu(currentKey ?? home)} trigger={['click']}>
      <Button type="text" icon={<Ellipsis size={16} />} aria-label="页签操作" />
    </Dropdown>}
    items={tabs.map((tab) => ({
      key: tab.key, closable: tab.key !== home,
      label: <Dropdown trigger={['contextMenu']} menu={tabMenu(tab.key)}><span>{tab.label}</span></Dropdown>,
    }))} />;
}
