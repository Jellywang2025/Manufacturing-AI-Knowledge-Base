import { Button, Dropdown } from 'antd';
import { LogOut, UserRound } from 'lucide-react';
import { useState } from 'react';
import { WorkbenchDrawer } from '../components/WorkbenchDrawer';
import type { Profile } from '../features/system/types';

export function PersonalMenu({ profile, onLogout }: { profile: Profile; onLogout: () => void }) {
  const [showProfile, setShowProfile] = useState(false);
  const role = profile.is_fde_admin ? 'FDE 超管' : profile.role_names?.join('、') || '企业成员';

  return <>
    <Dropdown trigger={['click']} menu={{ items: [
      { key: 'profile', label: '个人信息', onClick: () => setShowProfile(true) },
      { key: 'logout', label: '退出登录', icon: <LogOut size={14} />, onClick: onLogout },
    ] }}>
      <Button type="text" className="account-identity" icon={<UserRound size={16} />} aria-label="个人中心">
        <span>{profile.username}</span>
        {!profile.is_fde_admin && <small>{role}</small>}
      </Button>
    </Dropdown>
    {showProfile && <WorkbenchDrawer title="个人信息" size="form" onDismiss={() => setShowProfile(false)}>
      <dl className="summary-list">
        <div><dt>用户名</dt><dd>{profile.username}</dd></div>
        <div><dt>角色</dt><dd>{role}</dd></div>
      </dl>
    </WorkbenchDrawer>}
  </>;
}
