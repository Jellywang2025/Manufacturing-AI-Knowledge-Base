import { useCallback, useMemo, useState } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import { Brand, Button, Feedback } from '../components/ui';
import { ChangeInitialPassword, Login, type LoginResult } from '../features/auth/Login';
import { Organization } from '../features/system/Organization';
import { SystemSettings } from '../features/system/SystemSettings';
import type { Profile, Workspace } from '../features/system/types';
import { navigation } from '../layout/navigation';
import { Workbench } from '../layout/Workbench';
import { createApi } from '../lib/api';
import { useResource } from '../lib/use-resource';

const sessionKey = 'makb.session';
const publicApi = createApi();

export function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(sessionKey) ?? '');
  const [initialToken, setInitialToken] = useState('');
  const [notice, setNotice] = useState<string>();

  const logout = useCallback(() => {
    sessionStorage.removeItem(sessionKey);
    setToken('');
    setInitialToken('');
    setNotice(undefined);
  }, []);

  function login(result: LoginResult) {
    setNotice(undefined);
    if (result.must_change_password) {
      setInitialToken(result.access_token);
      return;
    }
    sessionStorage.setItem(sessionKey, result.access_token);
    setToken(result.access_token);
  }

  if (initialToken) return <ChangeInitialPassword api={createApi(initialToken, null, logout)} onCancel={logout} onChanged={() => {
    logout();
    setNotice('密码已更新，请使用新密码登录');
  }} />;
  if (!token) return <Login api={publicApi} onLogin={login} notice={notice} />;
  return <Authenticated key={token} token={token} logout={logout} />;
}

function Authenticated({ token, logout }: { token: string; logout: () => void }) {
  const [preferredWorkspace, setWorkspace] = useState<number | null>(null);
  const [revision, setRevision] = useState(0);
  const [retry, setRetry] = useState(0);
  const api = useMemo(() => createApi(token, null, logout), [token, logout]);
  const profile = useResource<Profile>(api, '/auth/me', retry);
  const workspaces = useResource<Workspace[]>(api, profile.value ? '/workspaces' : null, revision + retry);
  const activeWorkspace = workspaces.value?.find((workspace) => workspace.id === preferredWorkspace)
    ?? workspaces.value?.find((workspace) => workspace.id === profile.value?.workspace_id)
    ?? workspaces.value?.[0];
  const workspaceId = activeWorkspace?.id ?? null;
  const scopedApi = useMemo(() => createApi(token, workspaceId, logout), [token, workspaceId, logout]);

  const error = profile.error ?? workspaces.error;
  if (error) return <main className="login-page"><div className="login-card">
    <Brand /><Feedback error={error} />
    <div className="form-actions"><Button onClick={logout}>退出登录</Button><Button variant="primary" onClick={() => setRetry(retry + 1)}>重新连接</Button></div>
  </div></main>;
  if (!profile.value || (!workspaces.value && !revision)) return <main className="login-page" aria-busy="true"><p role="status">正在进入工作台…</p></main>;

  const user = profile.value;
  const target = user.is_fde_admin ? '/system/organization' : '/analysis/overview';
  return <Routes>
    <Route element={<Workbench profile={user} workspaces={workspaces.value ?? []} workspaceId={workspaceId} onWorkspace={setWorkspace} onLogout={logout} />}>
      <Route index element={<Navigate to={target} replace />} />
      <Route path="/system/organization" element={<Organization key={workspaceId} api={scopedApi} profile={user} workspace={activeWorkspace}
        workspaces={workspaces.value ?? []} onWorkspaceCreated={(id) => { setWorkspace(id); setRevision((value) => value + 1); }} />} />
      <Route path="/system/settings" element={user.is_fde_admin
        ? <SystemSettings key={workspaceId} api={scopedApi} workspace={activeWorkspace} /> : <Navigate to={target} replace />} />
      {navigation.filter((group) => !group.adminOnly || user.is_fde_admin).flatMap((group) => group.links.filter((link) => link.empty).map((link) =>
        <Route key={link.to} path={link.to} element={<div className="page-stack">
          <div className="page-heading"><h1>{link.label}</h1></div>
          <section className="panel empty-panel"><p>{link.empty}</p></section>
        </div>} />,
      ))}
      <Route path="*" element={<Navigate to={target} replace />} />
    </Route>
  </Routes>;
}
