import { QueryClientProvider } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { App as AntApp, Spin } from 'antd';
import { PageResult } from '../components/PageResult';
import { Button, Feedback } from '../components/Controls';
import { Brand } from '../components/Brand';
import { ChangeInitialPassword, Login, type LoginResult } from '../features/auth/Login';
import { ImCardPage, ImOAuthCallback, platformName } from '../features/im/entry';
import { createAttachmentTransfer } from '../features/fde-checklist/api';
import { createLibraryTransfer } from '../features/knowledge/library/api';
import { createReportDownload } from '../features/analytics/reports/api';
import type { Profile, Workspace } from '../features/system/types';
import { Workbench } from '../layout/Workbench';
import { createApi } from '../lib/api';
import { useRequestScope } from '../lib/use-request-scope';
import { useResource } from '../lib/use-resource';
import { useWorkbenchNavigation } from '../lib/workbench-navigation';
import { homeFor, pageAllows, registry, routeAt } from '../routes/registry';
import type { PageContext } from '../routes/page';
import { WorkbenchTheme } from '../theme/WorkbenchTheme';

const sessionKey = 'makb.session';
const publicApi = createApi();

export function App() {
  const location = useLocation();
  const navigate = useNavigate();
  const { bypass } = useWorkbenchNavigation();
  const navigation = useRef(navigate);
  useEffect(() => { navigation.current = navigate; }, [navigate]);
  const [token, setToken] = useState(() => sessionStorage.getItem(sessionKey) ?? '');
  const [initialToken, setInitialToken] = useState('');
  const [notice, setNotice] = useState<string>();

  const logout = useCallback(() => {
    sessionStorage.removeItem(sessionKey);
    setToken('');
    setInitialToken('');
    setNotice(undefined);
    bypass(() => { void navigation.current('/', { replace: true }); });
  }, [bypass]);

  const login = useCallback((result: LoginResult) => {
    setNotice(undefined);
    if (result.must_change_password) {
      setInitialToken(result.access_token);
      return;
    }
    sessionStorage.setItem(sessionKey, result.access_token);
    setToken(result.access_token);
  }, []);

  const oauth = /^\/im\/oauth\/([^/]+)\/callback$/.exec(location.pathname)?.[1];
  const form = /^\/im\/forms\/([a-f0-9]{32})$/.exec(location.pathname)?.[1];
  const detail = /^\/im\/cards\/([a-f0-9]{32})\/detail$/.exec(location.pathname)?.[1];

  return <WorkbenchTheme>
    {oauth && platformName(oauth) ? <ImOAuthCallback key={oauth} api={publicApi} platform={oauth} search={location.search} onLogin={login} />
      : form || detail ? <ImCardPage key={(form ?? detail)!} api={publicApi} handle={(form ?? detail)!} detail={Boolean(detail)} />
      : initialToken ? <ChangeInitialPassword api={createApi(initialToken, null, logout)} onCancel={logout} onChanged={() => {
      logout();
      setNotice('密码已更新，请使用新密码登录');
    }} /> : token ? <Authenticated key={token} token={token} logout={logout} />
      : <Login api={publicApi} onLogin={login} notice={notice} search={location.search} />}
  </WorkbenchTheme>;
}

function Authenticated({ token, logout }: { token: string; logout: () => void }) {
  const session = useRequestScope();
  const { pathname } = useLocation();
  useEffect(() => {
    // 与会话核验并行的只有静态模块。业务请求仍由授权后的页面发起，加载错误交给正式路由处理。
    void routeAt(pathname)?.preload?.().catch(() => undefined);
  }, [pathname]);
  return <QueryClientProvider client={session.client}>
    <SessionProfile token={token} logout={logout} signal={session.controller.signal} />
  </QueryClientProvider>;
}

function SessionProfile({ token, logout, signal }: { token: string; logout: () => void; signal: AbortSignal }) {
  const [retry, setRetry] = useState(0);
  const api = useMemo(() => createApi(token, null, logout, signal), [token, logout, signal]);
  const profile = useResource<Profile>(api, '/auth/me', retry, false, true);
  const workspaceResource = useResource<Workspace[]>(api, profile.value ? '/workspaces' : null, retry);
  const error = profile.error ?? workspaceResource.error;
  if (error) return <main className="login-page"><div className="login-card">
    <Brand /><Feedback error={error} />
    <div className="form-actions"><Button onClick={logout}>退出登录</Button><Button variant="primary" onClick={() => setRetry(retry + 1)}>重新连接</Button></div>
  </div></main>;
  if (!profile.value || !workspaceResource.value) return <main className="login-page" aria-busy="true"><Spin aria-label="正在进入工作台" /></main>;
  return <WorkspaceSelection token={token} logout={logout}
    profile={profile.value.permissions ? profile.value : { ...profile.value, permissions: [] }}
    available={workspaceResource.value} />;
}

function WorkspaceSelection({ token, logout, profile, available }: {
  token: string; logout: () => void; profile: Profile; available: Workspace[];
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const { bypass } = useWorkbenchNavigation();
  const { message } = AntApp.useApp();
  const [preferredWorkspace, setWorkspace] = useState<number | null>(null);
  const [switching, setSwitching] = useState(false);
  const [createdWorkspaces, setCreatedWorkspaces] = useState<Workspace[]>([]);
  const workspaces = profile.is_fde_admin
    ? [...available, ...createdWorkspaces.filter((item) => !available.some((workspace) => workspace.id === item.id))]
    : available.filter((item) => item.id === profile.workspace_id);
  const workspaceFromLink = profile.is_fde_admin && routeAt(location.pathname)?.workspaceLink
    ? new URLSearchParams(location.search).get('workspace') : null;
  const linkedWorkspace = workspaces.find((item) => String(item.id) === workspaceFromLink);
  const workspace = workspaceFromLink !== null ? linkedWorkspace
    : workspaces.find((item) => item.id === preferredWorkspace)
      ?? workspaces.find((item) => item.id === profile.workspace_id)
      ?? workspaces[0];
  const home = homeFor(profile);
  const homeReached = location.pathname === home && !location.search && !location.hash;
  useEffect(() => {
    if (switching && homeReached) setSwitching(false);
  }, [switching, homeReached]);
  const linkedId = linkedWorkspace?.id;
  useEffect(() => {
    if (linkedId !== undefined) setWorkspace(linkedId);
  }, [linkedId]);

  function switchWorkspace(id: number) {
    if (workspace?.id === id) return;
    setSwitching(true);
    setWorkspace(id);
    bypass(() => { void navigate(home, { replace: true }); });
  }

  // 在地址和工作空间同时切换前卸载旧壳层，避免旧地址被登记成新工作空间的页签。
  if (switching && !homeReached) return <main className="login-page" aria-busy="true"><Spin aria-label="正在切换工作空间" /></main>;

  return <ScopedWorkbench key={`${profile.user_id}:${workspace?.id ?? 'none'}`} token={token} logout={logout} profile={profile}
    workspace={workspace} workspaces={workspaces} home={home} onWorkspace={switchWorkspace}
    wrongWorkspace={workspaceFromLink !== null && !linkedWorkspace}
    onWorkspaceCreated={(created) => {
      setCreatedWorkspaces((current) => [...current, created]);
      switchWorkspace(created.id);
      void message.success('企业工作空间已建立');
    }} />;
}

function ScopedWorkbench({ token, logout, profile, workspace, workspaces, home, onWorkspace, onWorkspaceCreated, wrongWorkspace }: {
  token: string; logout: () => void; profile: Profile; workspace?: Workspace; workspaces: Workspace[];
  home: string; onWorkspace: (id: number) => void; onWorkspaceCreated: (workspace: Workspace) => void; wrongWorkspace: boolean;
}) {
  const scope = useRequestScope();
  const signal = scope.controller.signal;
  const workspaceId = workspace?.id ?? null;
  const api = useMemo(() => createApi(token, workspaceId, logout, signal), [token, workspaceId, logout, signal]);
  const attachmentTransfer = useMemo(() => createAttachmentTransfer(token, workspaceId, logout, signal), [token, workspaceId, logout, signal]);
  const libraryTransfer = useMemo(() => createLibraryTransfer(token, workspaceId, logout, signal), [token, workspaceId, logout, signal]);
  const reportDownload = useMemo(() => createReportDownload(token, workspaceId, logout, signal), [token, workspaceId, logout, signal]);
  const context: PageContext = {
    api, signal, token, logout, profile, workspace, workspaces, wrongWorkspace, onWorkspaceCreated,
    allows: (permission) => profile.is_fde_admin || profile.permissions.includes(permission),
    attachmentTransfer, libraryTransfer, reportDownload,
  };

  return <QueryClientProvider client={scope.client}><Routes>
    <Route element={<Workbench context={context} home={home} onWorkspace={onWorkspace} />}>
      <Route index element={home === '/' ? <PageResult status={403} home={home}
        description="当前账号没有可进入的工作台页面" /> : <Navigate to={home} replace />} />
      {registry.map((entry) => <Route key={entry.path} path={entry.pattern ?? entry.path}
        element={wrongWorkspace ? <PageResult status={403} home={home} description="无法访问链接指定的企业工作空间" />
          : pageAllows(entry, profile) ? <entry.Page context={context} /> : <PageResult status={403} home={home} />} />)}
      <Route path="*" element={<PageResult status={404} home={home} />} />
    </Route>
  </Routes></QueryClientProvider>;
}
