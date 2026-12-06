import { LogOut, Search, Shield } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link, NavLink, Outlet } from 'react-router-dom';
import { Brand, Button, Field, Modal } from '../components/ui';
import { canReadMapping } from '../features/ontology/mapping/types';
import { canReadRulings } from '../features/ontology/rulings/types';
import type { Profile, Workspace } from '../features/system/types';
import { paths, visibleNavigation } from './navigation';

export function Workbench({ profile, workspaces, workspaceId, onWorkspace, onLogout }: {
  profile: Profile; workspaces: Workspace[]; workspaceId: number | null;
  onWorkspace: (id: number) => void; onLogout: () => void;
}) {
  const [searchOpen, setSearchOpen] = useState(false);
  const [keyword, setKeyword] = useState('');
  const groups = visibleNavigation(profile.is_fde_admin, canReadMapping(profile), canReadRulings(profile));
  const matches = groups.flatMap((group) => group.links).filter((link) =>
    link.label.toLowerCase().includes(keyword.trim().toLowerCase()));

  useEffect(() => {
    function openSearch(event: KeyboardEvent) {
      if (event.defaultPrevented || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k') return;
      event.preventDefault();
      if (searchOpen || document.querySelector('dialog[open]')) return;
      setSearchOpen(true);
    }
    window.addEventListener('keydown', openSearch);
    return () => window.removeEventListener('keydown', openSearch);
  }, [searchOpen]);

  function closeSearch() {
    setSearchOpen(false);
    setKeyword('');
  }

  return <div className="workbench">
    <a className="skip-link" href="#workbench-content">跳转到主内容</a>
    <header className="topbar">
      <div className="topbar-start">
        <Brand />
        <div className="workspace-switch">
          {profile.is_fde_admin && workspaces.length > 1
            ? <select aria-label="企业工作空间" value={workspaceId ?? ''} onChange={(event) => onWorkspace(Number(event.target.value))}>
              {workspaces.map((workspace) => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
            </select>
            : <span>{workspaces.find((workspace) => workspace.id === workspaceId)?.name ?? '尚未建立企业工作空间'}</span>}
        </div>
      </div>
      <div className="topbar-end">
        <Button onClick={() => setSearchOpen(true)} aria-keyshortcuts="Control+K Meta+K"><Search size={15} aria-hidden="true" />搜索功能</Button>
        {profile.is_fde_admin && <span className="fde-badge"><Shield size={14} aria-hidden="true" />FDE 实施视角 · 仅超管可见</span>}
        <div className="account-identity">
          <span>{profile.username}</span>
          {!profile.is_fde_admin && <small>{profile.role_names?.join('、') || '企业成员'}</small>}
        </div>
        <Button aria-label="退出登录" onClick={onLogout}><LogOut size={15} aria-hidden="true" />退出</Button>
      </div>
    </header>
    <aside className="sidebar">
      <nav aria-label="工作台导航">
        {groups.map((group) => <section key={group.title} className={group.adminOnly ? 'nav-group nav-fde' : 'nav-group'}>
          <h2><group.icon size={15} aria-hidden="true" />{group.title}</h2>
          <ul>{group.links.map((link) => <li key={link.to}>
            <NavLink to={link.to} end={link.to === paths.mcpServices}>{link.label}</NavLink>
          </li>)}</ul>
        </section>)}
      </nav>
    </aside>
    <main id="workbench-content" className="main-content" tabIndex={-1}><Outlet /></main>
    {searchOpen && <Modal title="搜索工作台功能" onDismiss={closeSearch}>
      <Field label="功能名称"><input type="search" value={keyword} onChange={(event) => setKeyword(event.target.value)} /></Field>
      {matches.length ? <ul className="search-results">{matches.map((link) => <li key={link.to}><Link to={link.to} onClick={closeSearch}>{link.label}</Link></li>)}</ul>
        : <p className="muted">没有找到匹配的功能。</p>}
      <div className="form-actions"><Button onClick={closeSearch}>关闭搜索</Button></div>
    </Modal>}
  </div>;
}
