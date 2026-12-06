import { useCallback, useMemo, useState } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { Brand, Button, Feedback } from '../components/ui';
import { configureOverview, readOverview } from '../features/analytics/api';
import { OverviewPage } from '../features/analytics/overview/OverviewPage';
import { playbookRead, receivablesRead } from '../features/analytics/playbook/api';
import { PlaybookPage } from '../features/analytics/playbook/PlaybookPage';
import { createReportDownload, reportRead } from '../features/analytics/reports/api';
import { ReportsPage } from '../features/analytics/reports/ReportsPage';
import { ChangeInitialPassword, Login, type LoginResult } from '../features/auth/Login';
import { createAttachmentTransfer } from '../features/fde-checklist/api';
import { ArchivePage } from '../features/fde-checklist/ArchivePage';
import { ChecklistPage } from '../features/fde-checklist/ChecklistPage';
import { ExtractAndLoad } from '../features/ingestion/extract-and-load/ExtractAndLoad';
import { QualityAndGap } from '../features/ingestion/quality-and-gap/QualityAndGap';
import { KnowledgeChat } from '../features/knowledge/chat/KnowledgeChat';
import { ContractLedger } from '../features/knowledge/contracts/ContractLedger';
import { createLibraryTransfer } from '../features/knowledge/library/api';
import { Library } from '../features/knowledge/library/Library';
import { publishPermission } from '../features/mcp-services/api';
import { FdeGovernance } from '../features/mcp-services/fde-governance/FdeGovernance';
import { McpPublication } from '../features/mcp-services/readiness/McpPublication';
import { MappingPage } from '../features/ontology/mapping/MappingPage';
import { activatePermission, canReadMapping } from '../features/ontology/mapping/types';
import { RulingPage } from '../features/ontology/rulings/RulingPage';
import { canReadRulings } from '../features/ontology/rulings/types';
import { Organization } from '../features/system/Organization';
import { SystemSettings } from '../features/system/SystemSettings';
import type { Profile, Workspace } from '../features/system/types';
import { paths, visibleNavigation } from '../layout/navigation';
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
  const location = useLocation();
  const navigate = useNavigate();
  const [preferredWorkspace, setWorkspace] = useState<number | null>(null);
  const [createdWorkspaces, setCreatedWorkspaces] = useState<Workspace[]>([]);
  const [retry, setRetry] = useState(0);
  const api = useMemo(() => createApi(token, null, logout), [token, logout]);
  const profile = useResource<Profile>(api, '/auth/me', retry);
  const workspaceResource = useResource<Workspace[]>(api, profile.value ? '/workspaces' : null, retry);
  const workspaces = [...workspaceResource.value ?? [], ...createdWorkspaces.filter((item) =>
    !workspaceResource.value?.some((workspace) => workspace.id === item.id))];
  const reviewing = profile.value?.is_fde_admin && location.pathname === paths.fdeGovernance;
  const linkedLibrary = profile.value?.is_fde_admin
    && (location.pathname === paths.library || location.pathname.startsWith(`${paths.library}/`));
  const workspaceFromLink = reviewing || linkedLibrary
    ? new URLSearchParams(location.search).get('workspace') : null;
  const activeWorkspace = workspaces.find((workspace) => String(workspace.id) === workspaceFromLink)
    ?? workspaces.find((workspace) => workspace.id === preferredWorkspace)
    ?? workspaces.find((workspace) => workspace.id === profile.value?.workspace_id)
    ?? workspaces[0];
  const workspaceId = activeWorkspace?.id ?? null;
  const scopedApi = useMemo(() => createApi(token, workspaceId, logout), [token, workspaceId, logout]);
  const attachmentTransfer = useMemo(() => createAttachmentTransfer(token, workspaceId, logout), [token, workspaceId, logout]);
  const libraryTransfer = useMemo(() => createLibraryTransfer(token, workspaceId, logout), [token, workspaceId, logout]);
  const reportDownload = useMemo(() => createReportDownload(token, workspaceId, logout), [token, workspaceId, logout]);

  const error = profile.error ?? workspaceResource.error;
  if (error) return <main className="login-page"><div className="login-card">
    <Brand /><Feedback error={error} />
    <div className="form-actions"><Button onClick={logout}>退出登录</Button><Button variant="primary" onClick={() => setRetry(retry + 1)}>重新连接</Button></div>
  </div></main>;
  if (!profile.value || !workspaceResource.value) return <main className="login-page" aria-busy="true"><p role="status">正在进入工作台…</p></main>;

  const user = profile.value;
  const knowledgeContext = `${user.user_id}/${workspaceId}`;
  const target = user.is_fde_admin ? paths.organization : paths.overview;
  return <Routes>
    <Route element={<Workbench profile={user} workspaces={workspaces} workspaceId={workspaceId} onWorkspace={(id) => {
      if (reviewing && location.search) navigate(paths.fdeGovernance, { replace: true });
      if (linkedLibrary && workspaceFromLink !== null) navigate(paths.library, { replace: true });
      setWorkspace(id);
    }} onLogout={logout} />}>
      <Route index element={<Navigate to={target} replace />} />
      <Route path={paths.overview} element={<OverviewPage key={knowledgeContext} api={scopedApi} token={token}
        workspaceId={workspaceId} logout={logout} canRead={user.is_fde_admin || user.permissions?.includes(readOverview) === true}
        canConfigure={user.is_fde_admin || user.permissions?.includes(configureOverview) === true} />} />
      <Route path={paths.playbook} element={<PlaybookPage key={knowledgeContext} api={scopedApi}
        transfer={libraryTransfer} available={workspaceId !== null}
        canRead={user.is_fde_admin || user.permissions?.includes(playbookRead) === true}
        canReadReceivables={user.is_fde_admin || user.permissions?.includes(receivablesRead) === true}
        canSave={user.is_fde_admin || user.permissions?.includes(reportRead) === true} />} />
      <Route path={paths.reports} element={<ReportsPage key={knowledgeContext} api={scopedApi}
        transfer={libraryTransfer} download={reportDownload} available={workspaceId !== null}
        canRead={user.is_fde_admin || user.permissions?.includes(reportRead) === true} />} />
      <Route path={paths.organization} element={<Organization api={scopedApi} profile={user} workspace={activeWorkspace}
        workspaces={workspaces} onWorkspaceCreated={(workspace) => {
          setCreatedWorkspaces((current) => [...current, workspace]);
          setWorkspace(workspace.id);
        }} />} />
      <Route path={paths.settings} element={user.is_fde_admin
        ? <SystemSettings key={workspaceId} api={scopedApi} workspace={activeWorkspace} /> : <Navigate to={target} replace />} />
      <Route path={paths.fdeChecklist} element={user.is_fde_admin
        ? <ChecklistPage key={workspaceId} api={scopedApi} transfer={attachmentTransfer} workspace={activeWorkspace} /> : <Navigate to={target} replace />} />
      <Route path={paths.fdeArchive} element={user.is_fde_admin
        ? <ArchivePage key={workspaceId} api={scopedApi} transfer={attachmentTransfer} workspace={activeWorkspace} /> : <Navigate to={target} replace />} />
      <Route path={paths.fdeGovernance} element={user.is_fde_admin
        ? <FdeGovernance key={workspaceId} api={scopedApi} workspace={activeWorkspace}
          wrongWorkspace={workspaceFromLink !== null && workspaceFromLink !== String(workspaceId)} />
        : <Navigate to={target} replace />} />
      <Route path={paths.sources} element={<ExtractAndLoad key={workspaceId} api={scopedApi} profile={user} workspace={activeWorkspace} token={token} logout={logout} />} />
      <Route path={paths.dataQuality} element={<QualityAndGap key={workspaceId} api={scopedApi} profile={user} workspace={activeWorkspace} token={token} logout={logout} />} />
      <Route path={`${paths.library}/:documentId?`} element={<Library key={workspaceId}
        api={scopedApi} profile={user} workspace={activeWorkspace} token={token} logout={logout} />} />
      <Route path={paths.knowledgeChat} element={<KnowledgeChat key={knowledgeContext} api={scopedApi}
        transfer={libraryTransfer} hasWorkspace={workspaceId !== null}
        canRead={user.is_fde_admin || user.permissions?.includes('knowledge:read') === true} />} />
      <Route path={paths.contracts} element={canReadMapping(user)
        ? <ContractLedger key={knowledgeContext} api={scopedApi} transfer={libraryTransfer} hasWorkspace={workspaceId !== null} />
        : <Navigate to={target} replace />} />
      <Route path={paths.dataMapping} element={canReadMapping(user)
        ? <MappingPage key={workspaceId} api={scopedApi} hasWorkspace={workspaceId !== null}
          canEdit={user.is_fde_admin || user.permissions.includes(activatePermission)} />
        : <Navigate to={target} replace />} />
      <Route path={paths.dataMetrics} element={canReadRulings(user)
        ? <RulingPage key={workspaceId} api={scopedApi} profile={user} hasWorkspace={workspaceId !== null} />
        : <Navigate to={target} replace />} />
      <Route path={paths.mcpServices} element={<McpPublication key={workspaceId} api={scopedApi}
        hasWorkspace={workspaceId !== null} canPublish={user.is_fde_admin || user.permissions?.includes(publishPermission) === true}
        canAudit={user.is_fde_admin || user.permissions?.includes('system:audit:read') === true}
        canManageTokens={user.is_fde_admin} />} />
      {visibleNavigation(user.is_fde_admin).flatMap((group) => group.links.filter((link) => link.empty).map((link) =>
        <Route key={link.to} path={link.to} element={<div className="page-stack">
          <div className="page-heading"><h1>{link.label}</h1></div>
          <section className="panel empty-panel"><p>{link.empty}</p></section>
        </div>} />,
      ))}
      <Route path="*" element={<Navigate to={target} replace />} />
    </Route>
  </Routes>;
}
