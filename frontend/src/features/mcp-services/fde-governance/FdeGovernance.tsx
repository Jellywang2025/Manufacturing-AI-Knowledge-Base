import { BusinessTable } from '../../../components/BusinessTable';
import { useEffect, useState, type ReactNode } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { ConfirmDialog, FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { paths } from '../../../layout/navigation';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { Workspace } from '../../system/types';
import { readinessPath, type GapWarning, type Readiness } from '../api';
import { ProposalFields } from './ProposalFields';
import './governance.css';

const endpoint = '/services/mcp/fde';
const decisions = { confirm: '确认生效', reject: '驳回' } as const;
const outcomes = { PENDING: '待确认', CONFIRMED: '已确认', REJECTED: '已驳回' } as const;
type Decision = keyof typeof decisions;
type Draft = {
  id: number;
  kind: string;
  title: string;
  summary?: string;
  status: keyof typeof outcomes;
  arguments?: Record<string, unknown>;
  created_at: string;
  decided_at?: string | null;
  applied_document_id?: number | null;
  review_url: string;
};
type Credential = {
  id: number;
  name: string;
  token_mask: string;
  expires_at: string;
  revoked_at: string | null;
  status?: 'ACTIVE' | 'EXPIRED' | 'REVOKED';
};
type IssuedCredential = Credential & { plain_token: string };

function LocalTime({ value }: { value?: string | null }) {
  return value ? <time dateTime={value}>{new Date(value).toLocaleString('zh-CN', { hour12: false })}</time> : null;
}

function TokenPanel({ api }: { api: Api }) {
  const [name, setName] = useState('');
  const [minutes, setMinutes] = useState(15);
  const [issuing, setIssuing] = useState(false);
  const [issued, setIssued] = useState<IssuedCredential>();
  const [copyStatus, setCopyStatus] = useState('');
  const [revoking, setRevoking] = useState<Credential>();
  const mutation = useMutation();
  const tokens = useResource<Credential[]>(api, endpoint + '/tokens', mutation.revision, true);
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    const expiresNext = Math.min(...(tokens.value ?? []).flatMap((token) => {
      const expiry = Date.parse(token.expires_at);
      return token.status === 'ACTIVE' && expiry > now ? [expiry] : [];
    }));
    if (Number.isFinite(expiresNext)) {
      const timer = window.setTimeout(() => setNow(Date.now()), Math.max(0, expiresNext - Date.now()));
      return () => window.clearTimeout(timer);
    }
  }, [tokens.value, now]);

  function issue() {
    void mutation.run(async () => {
      const expiresAt = new Date(Date.now() + minutes * 60_000);
      const token = await api<IssuedCredential>(endpoint + '/tokens', {
        method: 'POST', body: { name: name.trim(), expires_at: expiresAt.toISOString() },
      });
      setIssuing(false);
      setCopyStatus('');
      setIssued(token);
      setName('');
    }, '');
  }

  function revoke(token: Credential) {
    void mutation.run(async () => {
      await api<void>(endpoint + '/tokens/' + token.id + '/revoke', { method: 'POST' });
      setRevoking(undefined);
    }, '');
  }

  async function copyToken(token: IssuedCredential) {
    try {
      await navigator.clipboard.writeText(token.plain_token);
      setCopyStatus('已复制');
    } catch {
      setCopyStatus('无法自动复制，请选中令牌后复制。');
    }
  }

  return <Panel title="实施治理令牌">
    <div className="governance-toolbar">
      <p className="muted">令牌仅用于当前企业工作空间，有效期最长一小时。</p>
      <Button variant="primary" onClick={() => setIssuing(true)}>签发治理令牌</Button>
    </div>
    {!issuing && !revoking && <Feedback error={mutation.result.error} />}
    <ResourceState state={tokens}>{(entries) => entries.length === 0
      ? <p className="muted">还没有签发治理令牌。</p>
      : <div className="table-scroll"><BusinessTable id="fdeTokens" className="governance-table" rows={entries.map((token) => {
        const expired = token.status === 'EXPIRED' || (token.status === 'ACTIVE' && Date.parse(token.expires_at) <= now);
        return { ...token, label: token.revoked_at ? '已吊销' : expired ? '已过期' : '有效' };
      })} rowKey="id" columns={[
        { title: '名称', dataIndex: 'name', render: (_, token) => <>{token.name}<small>{token.token_mask}</small></> },
        { title: '到期时间', dataIndex: 'expires_at', render: (_, token) => <LocalTime value={token.expires_at} /> },
        { title: '状态', dataIndex: 'label' },
        { title: '操作', key: 'actions', fixed: 'right', render: (_, token) =>
          token.label === '有效' && <Button onClick={() => setRevoking(token)}>吊销</Button> },
      ]} /></div>}</ResourceState>
    <details className="governance-connect">
      <summary>连接治理服务</summary>
      <dl>
        <dt>内网地址</dt><dd><code>{window.location.origin}/mcp/fde/sse</code></dd>
        <dt>内网凭据</dt><dd>在客户端的 Authorization 请求头中使用 Bearer 令牌。</dd>
        <dt>本地启动</dt><dd><code>python -m app.modules.mcp_server.transport --surface fde</code></dd>
        <dt>本地凭据</dt><dd>在已配置应用运行环境的客户端进程中设置 <code>MAKB_FDE_MCP_TOKEN</code>。</dd>
      </dl>
    </details>
    {issuing && <FormDrawer title="签发治理令牌" onDismiss={() => { if (!mutation.pending) setIssuing(false); }}>
      <form className="governance-form" onSubmit={(event) => { event.preventDefault(); issue(); }}>
        <Field label="令牌名称"><input required maxLength={120} value={name} onChange={(event) => setName(event.target.value)} /></Field>
        <Field label="有效期"><select value={minutes} onChange={(event) => setMinutes(Number(event.target.value))}>
          <option value={5}>5 分钟</option><option value={15}>15 分钟</option>
          <option value={30}>30 分钟</option><option value={60}>60 分钟</option>
        </select></Field>
        <Feedback error={mutation.result.error} />
        <div className="form-actions"><Button disabled={mutation.pending} onClick={() => setIssuing(false)}>取消</Button>
          <Button type="submit" variant="primary" disabled={!name.trim() || mutation.pending}>确认签发</Button></div>
      </form>
    </FormDrawer>}
    {issued && <WorkbenchDrawer title="保存治理令牌" hideClose onDismiss={() => setIssued(undefined)}>
      <p>令牌只在签发时显示，请复制并妥善保存。</p>
      <code className="governance-secret">{issued.plain_token}</code>
      {copyStatus && <p role="status">{copyStatus}</p>}
      <div className="form-actions"><Button onClick={() => void copyToken(issued)}>复制令牌</Button>
        <Button variant="primary" onClick={() => setIssued(undefined)}>我已保存</Button></div>
    </WorkbenchDrawer>}
    {revoking && <ConfirmDialog title="吊销治理令牌" onDismiss={() => { if (!mutation.pending) setRevoking(undefined); }}>
      <p>吊销「{revoking.name}」后，客户端无法继续调用治理工具。</p>
      <Feedback error={mutation.result.error} />
      <div className="form-actions"><Button disabled={mutation.pending} onClick={() => setRevoking(undefined)}>取消</Button>
        <Button variant="danger" disabled={mutation.pending} onClick={() => revoke(revoking)}>确认吊销</Button></div>
    </ConfirmDialog>}
  </Panel>;
}

function DraftQueue({ api, revision }: { api: Api; revision: number }) {
  const queue = useResource<Draft[]>(api, endpoint + '/drafts', revision, true);
  return <Panel title="待确认草案"><ResourceState state={queue}>{(items) => items.length > 0
    ? <ul className="governance-queue">{items.map((draft) => <li key={draft.id}>
      <Link className="governance-link" to={draft.review_url}>{draft.title}</Link>
      <small>草案号 {draft.id} · <LocalTime value={draft.created_at} /></small>
    </li>)}</ul> : <p className="muted">当前没有待确认的草案。</p>}</ResourceState></Panel>;
}

function DraftReview({ api, id, workspaceId }: { api: Api; id: string; workspaceId: number }) {
  const path = endpoint + '/drafts/' + id;
  const resource = useResource<Draft>(api, path);
  const [resolved, setResolved] = useState<Draft>();
  const [decision, setDecision] = useState<{
    choice: Decision; warningRevision?: string; warnings?: GapWarning[];
  }>();
  const [inspection, setInspection] = useState(0);
  const mutation = useMutation();
  const draft = resolved ?? resource.value;
  const needsGate = draft?.kind === 'publication' && draft.arguments?.published === true && draft.status === 'PENDING';
  const gate = useResource<Readiness>(api, needsGate ? readinessPath : null, inspection);
  const blocked = needsGate && (!gate.value || gate.value.status === 'red'
    || (gate.value.status === 'yellow' && !gate.value.warning_revision));

  function reviewDecision(choice: Decision) {
    const snapshot = choice === 'confirm' && gate.value?.status === 'yellow' ? gate.value : null;
    setDecision({
      choice, warningRevision: snapshot?.warning_revision ?? undefined, warnings: snapshot?.warnings,
    });
  }

  function submit({ choice, warningRevision }: NonNullable<typeof decision>) {
    void mutation.run(async () => {
      try {
        setResolved(await api<Draft>(path + '/' + choice, {
          method: 'POST', body: warningRevision ? { warning_revision: warningRevision } : undefined,
        }));
        setDecision(undefined);
      } catch (error) {
        if (needsGate && error instanceof ApiError && error.status === 409) {
          setDecision(undefined);
          setInspection((value) => value + 1);
        }
        throw error;
      }
    }, '');
  }

  let gateNotice: ReactNode;
  if (needsGate) {
    gateNotice = <ResourceState state={gate}>{(value) => <div className="governance-gate">
      <p>{value.status === 'red' ? '当前有阻断项，处理后才可发布。'
        : value.status === 'yellow' ? '发布后每次调用均会带上数据缺口与使用限制。' : '当前发布检查已通过。'}</p>
      <ul>{value.blockers.map((item) => <li key={item.code}>{item.message}</li>)}
        {value.warnings.map((item) => <li key={item.code}>{item.message}<small>{item.limitation}</small></li>)}</ul>
    </div>}</ResourceState>;
  }
  return <>
    <Link className="governance-link governance-back" to={`${paths.fdeGovernance}?workspace=${workspaceId}`}>返回待确认草案</Link>
    <ResourceState state={{ error: resource.error, value: draft }}>{(current) =>
      <Panel title={current.title}>
        <div className="governance-toolbar"><span className="governance-state" role="status">{outcomes[current.status]}</span>
          <LocalTime value={current.decided_at ?? current.created_at} /></div>
        {current.summary && <p>{current.summary}</p>}
        {current.arguments && <ProposalFields values={current.arguments} />}
        {current.applied_document_id && <Link className="governance-link"
          to={`${paths.library}/${current.applied_document_id}?workspace=${workspaceId}`}>打开已转存的企业资料</Link>}
        {current.kind === 'ruling' && <p className="muted">裁决卡建立后，由指定的数据所有者在指标口径裁决中确认口径。</p>}
        {gateNotice}
        {!decision && <Feedback error={mutation.result.error} />}
        {current.status === 'PENDING' && <div className="form-actions">
          <Button onClick={() => reviewDecision('reject')}>驳回</Button>
          <Button variant="primary" disabled={blocked} onClick={() => reviewDecision('confirm')}>确认生效</Button>
        </div>}
      </Panel>}</ResourceState>
    {decision && <ConfirmDialog title={decision.choice === 'confirm' ? '确认草案' : '驳回草案'}
      onDismiss={() => { if (!mutation.pending) setDecision(undefined); }}>
      <p>{decision.choice === 'reject' ? '驳回后，此草案将结束审阅。' : '请核对上方变更内容，确认后系统将应用草案。'}</p>
      {decision.warnings && <ul className="governance-gate">{decision.warnings.map((warning) => (
        <li key={warning.code}>{warning.message}<small>{warning.limitation}</small></li>
      ))}</ul>}
      <Feedback error={mutation.result.error} />
      <div className="form-actions"><Button disabled={mutation.pending} onClick={() => setDecision(undefined)}>取消</Button>
        <Button variant={decision.choice === 'confirm' ? 'primary' : 'danger'}
          disabled={mutation.pending || (decision.choice === 'confirm' && blocked)}
          onClick={() => submit(decision)}>{decisions[decision.choice]}</Button></div>
    </ConfirmDialog>}
  </>;
}

export function FdeGovernance({ api, workspace, wrongWorkspace }: {
  api: Api; workspace?: Workspace; wrongWorkspace: boolean;
}) {
  const [params] = useSearchParams();
  const [revision, setRevision] = useState(0);
  const id = params.get('draft');
  const validId = id && /^[1-9][0-9]{0,9}$/.test(id) && Number(id) <= 2_147_483_647;
  return <div className="page-stack governance-page">
    <div className="page-heading"><h1>治理令牌与待确认草案</h1>
      {workspace && !wrongWorkspace && <p>{workspace.name}</p>}
    </div>
    {wrongWorkspace ? <Feedback error="无法打开该草案，请检查是否有权访问对应的企业工作空间。" />
      : !workspace ? <p className="muted">请选择要管理的企业工作空间。</p>
        : id ? validId ? <DraftReview key={id} id={id} api={api} workspaceId={workspace.id} /> : <Feedback error="草案入口无效。" />
          : <div className="governance-grid"><TokenPanel api={api} /><div className="governance-queue-stack">
            <div className="governance-refresh"><Button onClick={() => setRevision((value) => value + 1)}>刷新待确认草案</Button></div>
            <DraftQueue api={api} revision={revision} />
          </div></div>}
  </div>;
}
