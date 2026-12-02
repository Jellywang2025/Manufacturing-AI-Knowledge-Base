import { useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Modal, Panel, ResourceState } from '../../components/ui';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import type { AuditLog, Employee, McpToken, Role } from './types';

const tokenPath = '/system/mcp-tokens';
const dateTime = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });

function dateText(value: string) {
  return dateTime.format(new Date(value));
}

export function TokensPanel({ api }: { api: Api }) {
  const issuance = useMutation();
  const revocation = useMutation();
  const tokens = useResource<McpToken[]>(api, tokenPath, issuance.revision + revocation.revision);
  const users = useResource<Employee[]>(api, '/system/users');
  const roles = useResource<Role[]>(api, '/system/roles');
  const [plainToken, setPlainToken] = useState('');
  const [boundType, setBoundType] = useState<'user' | 'role'>('user');
  const [revoking, setRevoking] = useState<McpToken>();
  const [copied, setCopied] = useState<string>();

  function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    void issuance.run(async () => {
      const { plain_token } = await api<{ plain_token: string }>(tokenPath, { method: 'POST', body: {
        name: form.get('name'),
        expires_at: new Date(String(form.get('expires_at'))).toISOString(),
        [boundType === 'user' ? 'bound_user_id' : 'bound_role_id']: Number(form.get('bound_id')),
      } });
      element.reset();
      setCopied(undefined);
      setPlainToken(plain_token);
    }, 'MCP 令牌已签发');
  }

  return <div className="organization-grid">
    <Panel title="受限 MCP 令牌"><ResourceState state={tokens}>{(items) => items.length ? <div className="table-scroll"><table>
      <thead><tr><th scope="col">名称</th><th scope="col">令牌</th><th scope="col">有效期</th><th scope="col">状态</th><th scope="col">操作</th></tr></thead>
      <tbody>{items.map((token) => {
        const revoked = token.revoked_at !== null;
        const expired = new Date(token.expires_at).getTime() <= Date.now();
        let state = '有效';
        if (revoked) state = '已吊销';
        else if (expired) state = '已过期';
        return <tr key={token.id}><td>{token.name}</td><td className="code-text">{token.token_mask}</td>
          <td className="tabular">{dateText(token.expires_at)}</td><td>{state}</td>
          <td>{!revoked && !expired && <Button aria-label={`吊销${token.name}`} onClick={() => setRevoking(token)}>吊销</Button>}</td>
        </tr>;
      })}</tbody>
    </table></div> : <p className="muted">尚未签发 MCP 令牌。</p>}</ResourceState>
      <Feedback message={revocation.result.message} />
    </Panel>
    <Panel title="签发令牌"><ResourceState state={users}>{(employees) => <ResourceState state={roles}>{(availableRoles) => <form className="form-stack" onSubmit={issue}>
      <Field label="令牌名称"><input required name="name" maxLength={120} /></Field>
      <Field label="绑定身份"><select value={boundType} onChange={(event) => setBoundType(event.target.value as 'user' | 'role')}><option value="user">企业用户</option><option value="role">企业角色</option></select></Field>
      <Field label={boundType === 'user' ? '企业用户' : '企业角色'}><select key={boundType} name="bound_id" required>
        <option value="">请选择</option>{boundType === 'user' ? employees.map((user) => <option key={user.id} value={user.id}>{user.username}</option>)
          : availableRoles.map((role) => <option key={role.id} value={role.id}>{role.name}</option>)}
      </select></Field>
      <Field label="有效期至"><input type="datetime-local" name="expires_at" required /></Field>
      <div className="form-actions"><Button variant="primary" type="submit" disabled={issuance.pending}>签发令牌</Button></div>
    </form>}</ResourceState>}</ResourceState><Feedback {...issuance.result} /></Panel>
    {plainToken && <Modal title="保存新签发的令牌">
      <p>令牌仅在此显示一次，请复制后妥善保管。</p>
      <Field label="令牌明文"><input className="code-text" value={plainToken} readOnly onFocus={(event) => event.target.select()} /></Field>
      <Feedback message={copied} />
      <div className="form-actions">
        {navigator.clipboard && <Button onClick={async () => {
          try { await navigator.clipboard.writeText(plainToken); setCopied('令牌已复制'); }
          catch { setCopied('请选中令牌并手动复制'); }
        }}>复制令牌</Button>}
        <Button variant="primary" onClick={() => setPlainToken('')}>关闭</Button>
      </div>
    </Modal>}
    {revoking && <Modal title="吊销令牌">
      <p>吊销后，使用「{revoking.name}」的外部应用将立即失去访问权限。</p>
      <Feedback error={revocation.result.error} />
      <div className="form-actions"><Button disabled={revocation.pending} onClick={() => setRevoking(undefined)}>取消</Button>
        <Button variant="danger" disabled={revocation.pending} onClick={() => void revocation.run(async () => {
          await api<void>(`${tokenPath}/${revoking.id}/revoke`, { method: 'POST' });
          setRevoking(undefined);
        }, '令牌已吊销')}>确认吊销</Button></div>
    </Modal>}
  </div>;
}

const actionLabels: Record<string, string> = {
  'auth.login': '登录', 'auth.change_password': '修改密码', 'workspace.create': '建立工作空间',
  'department.create': '创建部门', 'role.create': '创建角色', 'role.update': '更新角色权限',
  'user.create': '开通企业用户', 'mcp.issue': '签发 MCP 令牌', 'mcp.revoke': '吊销 MCP 令牌',
  'mcp.authenticate': 'MCP 令牌认证', 'model.update': '更新模型设置',
  'model.test.success': '模型连接测试通过', 'model.test.failure': '模型连接测试失败',
};

export function AuditPanel({ api }: { api: Api }) {
  const [revision, setRevision] = useState(0);
  const logs = useResource<AuditLog[]>(api, '/system/audit-logs', revision);

  return <Panel title="审计日志">
    <div className="list-actions"><Button onClick={() => setRevision((value) => value + 1)}>刷新日志</Button></div>
    <ResourceState state={logs}>{(items) => items.length ? <div className="table-scroll"><table>
      <thead><tr><th scope="col">时间</th><th scope="col">操作</th><th scope="col">操作人编号</th><th scope="col">记录编号</th></tr></thead>
      <tbody>{items.map((item) => <tr key={item.id}><td className="tabular">{dateText(item.created_at)}</td>
        <td>{actionLabels[item.action] ?? item.action}</td><td className="tabular">{item.user_id ?? '—'}</td><td className="tabular">{item.resource_id ?? '—'}</td>
      </tr>)}</tbody>
    </table></div> : <p className="muted">当前工作空间暂无审计日志。</p>}</ResourceState>
  </Panel>;
}
