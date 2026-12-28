import { Button, Space } from 'antd';
import { Bell, Menu, PanelLeftClose, PanelLeftOpen, Shield } from 'lucide-react';
import { useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { Brand } from '../components/Brand';
import { WorkbenchDrawer } from '../components/WorkbenchDrawer';
import { assistantIcon as AssistantIcon, assistantRoute, pageAllows } from '../routes/registry';
import type { PageContext } from '../routes/page';
import { Notifications } from './Notifications';
import { PersonalMenu } from './PersonalMenu';

export function WorkbenchBrand({ narrow, compact, collapsed, toggle }: { narrow: boolean; compact: boolean; collapsed: boolean; toggle: () => void }) {
  const Icon = narrow ? Menu : collapsed ? PanelLeftOpen : PanelLeftClose;
  return <Space className="workbench-brand">
    {(!compact || narrow) && <Button type="text" aria-label={narrow ? '打开导航' : collapsed ? '展开导航' : '折叠导航'}
      aria-expanded={!collapsed} icon={<Icon size={17} />} onClick={(event) => { event.stopPropagation(); toggle(); }} />}
    <Brand />
  </Space>;
}

export function WorkbenchActions({ context }: { context: PageContext }) {
  const { profile } = context;
  const location = useLocation();
  const [assistant, setAssistant] = useState(false);
  const [notifications, setNotifications] = useState(false);
  const showAssistant = pageAllows(assistantRoute, profile);
  return <Space size={6} className="workbench-actions" role="group" aria-label="全局操作">
    {showAssistant && <Button type="text" aria-label={assistantRoute.name} title={assistantRoute.name}
      icon={<AssistantIcon size={17} />} onClick={() => setAssistant(true)} />}
    <Notifications context={context} open={notifications} toggle={() => setNotifications((value) => !value)} icon={<Bell size={17} />} />
    {profile.is_fde_admin && <span className="fde-badge" title="FDE 实施视角 · 仅超管可见">
      <Shield size={14} aria-hidden="true" /><span>FDE 实施视角 · 仅超管可见</span></span>}
    <PersonalMenu profile={profile} api={context.api} onLogout={context.logout} />
    {assistant && showAssistant && <WorkbenchDrawer title={assistantRoute.name} onDismiss={() => setAssistant(false)}>
      {location.pathname !== assistantRoute.path && <Link to={assistantRoute.path} onClick={() => setAssistant(false)}>打开对话工作台</Link>}
      <assistantRoute.Page context={context} />
    </WorkbenchDrawer>}
  </Space>;
}
