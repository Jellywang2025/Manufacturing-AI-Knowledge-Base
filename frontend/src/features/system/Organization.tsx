import { Building2, ChevronRight, Plus, UsersRound } from 'lucide-react';
import { useState, type FormEvent, type ReactNode } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../components/Controls';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { AuditPanel, TokensPanel } from './TokensAndAudit';
import { dataScopes, type DataScope, type Department, type Employee, type Permission, type Profile, type Role, type Workspace } from './types';

const sections = [
  { id: 'workspaces', label: '工作空间' },
  { id: 'departments', label: '部门' },
  { id: 'roles', label: '角色与权限' },
  { id: 'users', label: '企业用户' },
  { id: 'tokens', label: 'MCP 令牌' },
  { id: 'audit', label: '审计日志' },
] as const;

type SectionProps = { api: Api; admin: boolean; profile: Profile };

export function Organization({ api, profile, workspace, workspaces, onWorkspaceCreated }: {
  api: Api; profile: Profile; workspace?: Workspace; workspaces: Workspace[]; onWorkspaceCreated: (workspace: Workspace) => void;
}) {
  const [section, setSection] = useState<(typeof sections)[number]['id']>('workspaces');
  const admin = profile.is_fde_admin;
  const permissions = new Set(profile.permissions);
  const visible = sections.filter(({ id }) => id === 'workspaces' || admin
    || (id === 'departments' && (permissions.has('system:dept:read') || permissions.has('system:dept:create')))
    || (id === 'roles' && permissions.has('system:role:read'))
    || (id === 'users' && permissions.has('system:user:read'))
    || (id === 'audit' && permissions.has('system:audit:read')));
  const props = { api, admin, profile };
  let content: ReactNode;
  if (section === 'workspaces') content = <Workspaces api={api} admin={admin} workspaces={workspaces} selected={workspace?.id} onCreated={onWorkspaceCreated} />;
  else if (!workspace) content = <section className="panel empty-panel"><p>请先建立企业工作空间，再配置组织和权限。</p></section>;
  else if (section === 'departments') content = <Departments key={workspace.id} {...props} />;
  else if (section === 'roles') content = <Roles key={workspace.id} {...props} />;
  else if (section === 'users') content = <Users key={workspace.id} {...props} />;
  else if (section === 'tokens') content = <TokensPanel key={workspace.id} api={api} />;
  else content = <AuditPanel key={workspace.id} api={api} />;

  return <div className="page-stack">
    <div className="page-heading"><h1>组织与权限</h1>{workspace && <p>{workspace.name}</p>}</div>
    <nav className="section-nav" aria-label="组织与权限栏目">
      {visible.map(({ id, label }) => <Button key={id} aria-pressed={section === id} onClick={() => setSection(id)}>{label}</Button>)}
    </nav>
    {content}
  </div>;
}

function Workspaces({ api, admin, workspaces, selected, onCreated }: {
  api: Api; admin: boolean; workspaces: Workspace[]; selected?: number; onCreated: (workspace: Workspace) => void;
}) {
  const mutation = useMutation();

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    void mutation.run(async () => {
      const workspace = await api<Workspace>('/workspaces', { method: 'POST', body: { name: form.get('name'), code: form.get('code') } });
      element.reset();
      onCreated(workspace);
    }, '企业工作空间已建立');
  }

  return <div className="organization-grid">
    <Panel title="企业工作空间">
      {workspaces.length ? <ul className="workspace-list">{workspaces.map((workspace) => <li key={workspace.id}>
        <Building2 size={17} aria-hidden="true" /><div><span>{workspace.name}</span><small className="code-text">{workspace.code}</small></div>
        {workspace.id === selected && <span className="quiet-status"><span />当前工作空间</span>}
      </li>)}</ul> : <p className="muted">尚未建立企业工作空间。</p>}
    </Panel>
    {admin && <Panel title="新建工作空间"><form className="form-stack" onSubmit={create}>
      <Field label="企业名称"><input name="name" required maxLength={120} /></Field>
      <Field label="工作空间编码" hint="使用小写字母、数字、短横线或下划线"><input name="code" required maxLength={80} pattern="[a-z0-9][a-z0-9_\x2D]{0,79}" /></Field>
      <Feedback {...mutation.result} />
      <div className="form-actions"><Button variant="primary" type="submit" disabled={mutation.pending}><Plus size={15} aria-hidden="true" />建立工作空间</Button></div>
    </form></Panel>}
  </div>;
}

function Departments({ api, admin, profile }: SectionProps) {
  const canRead = admin || profile.permissions.includes('system:dept:read');
  const canCreate = admin || profile.permissions.includes('system:dept:create');
  const mutation = useMutation();
  const [selected, setSelected] = useState<Department>();
  const departments = useResource<Department[]>(api, canRead ? '/system/depts' : null, mutation.revision);
  const children = useResource<Department[]>(api, selected ? `/system/depts/${selected.id}/descendants` : null, mutation.revision);

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    void mutation.run(async () => {
      await api('/system/depts', { method: 'POST', body: { name: form.get('name'), parent_id: Number(form.get('parent_id')) || null } });
      element.reset();
    }, '部门已创建');
  }

  return <div className="organization-grid">
    {canRead && <Panel title="部门树">
      <ResourceState state={departments}>{(items) => <DepartmentTree items={items} selected={selected?.id} onSelect={setSelected} />}</ResourceState>
      {selected && <div className="department-details"><h3>{selected.name}的下级部门</h3>
        <ResourceState state={children}>{(items) => items.length ? <ul className="detail-list">{items.map((item) => <li key={item.id}>{item.name}</li>)}</ul> : <p className="muted">该部门没有下级部门。</p>}</ResourceState>
      </div>}
    </Panel>}
    {canCreate && <Panel title="新建部门"><form className="form-stack" onSubmit={create}>
      <Field label="部门名称"><input name="name" required maxLength={120} /></Field>
      {canRead ? <Field label="上级部门"><select name="parent_id"><option value="">无上级部门</option>{departments.value?.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></Field>
        : <p className="muted">当前权限可创建一级部门。</p>}
      <Feedback {...mutation.result} /><div className="form-actions"><Button variant="primary" type="submit" disabled={mutation.pending}>创建部门</Button></div>
    </form></Panel>}
  </div>;
}

function DepartmentTree({ items, selected, onSelect }: { items: Department[]; selected?: number; onSelect: (item: Department) => void }) {
  if (!items.length) return <p className="muted">尚未建立部门。</p>;
  const nodes = new Map<number | null, Department[]>();
  for (const item of items) {
    const siblings = nodes.get(item.parent_id) ?? [];
    siblings.push(item);
    nodes.set(item.parent_id, siblings);
  }
  function branch(parent: number | null): ReactNode {
    const entries = nodes.get(parent);
    if (!entries) return null;
    return <ul className="department-branch">{entries.map((item) => <li key={item.id}>
      <button type="button" aria-pressed={selected === item.id} onClick={() => onSelect(item)}><ChevronRight size={14} aria-hidden="true" />{item.name}</button>
      {branch(item.id)}
    </li>)}</ul>;
  }
  return branch(null);
}

function Roles({ api, admin }: SectionProps) {
  const mutation = useMutation();
  const [edit, setEdit] = useState<Role>();
  const roles = useResource<Role[]>(api, '/system/roles', mutation.revision);
  const departments = useResource<Department[]>(api, admin ? '/system/depts' : null);
  const permissions = useResource<Permission[]>(api, admin ? '/system/permissions' : null);

  return <div className="organization-grid">
    <Panel title="企业角色"><ResourceState state={roles}>{(items) => items.length ? <ul className="workspace-list">
      {items.map((role) => <li key={role.id}><UsersRound size={17} aria-hidden="true" /><div>
        <span>{role.name}</span><small>{dataScopes[role.data_scope]} · {role.permissions.length} 项操作权限</small>
      </div>{admin && <Button aria-label={`编辑${role.name}`} onClick={() => setEdit(role)}>编辑</Button>}</li>)}
    </ul> : <p className="muted">尚未配置企业角色。</p>}</ResourceState></Panel>
    {admin && <Panel title={edit ? '编辑角色' : '新建角色'}>
      <ResourceState state={departments}>{(depts) => <ResourceState state={permissions}>{(items) =>
        <RoleForm key={`${edit?.id ?? 'new'}-${mutation.revision}`} role={edit} departments={depts} permissions={items} pending={mutation.pending} onReset={() => setEdit(undefined)} onSave={(body) => void mutation.run(async () => {
          await api(edit ? `/system/roles/${edit.id}` : '/system/roles', { method: edit ? 'PUT' : 'POST', body });
          setEdit(undefined);
        }, '角色与权限已保存')} />
      }</ResourceState>}</ResourceState>
      <Feedback {...mutation.result} />
    </Panel>}
  </div>;
}

function RoleForm({ role, departments, permissions, pending, onReset, onSave }: {
  role?: Role; departments: Department[]; permissions: Permission[]; pending: boolean;
  onReset: () => void; onSave: (body: object) => void;
}) {
  const [scope, setScope] = useState<DataScope>(role?.data_scope ?? 'SELF_ONLY');

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    onSave({ name: form.get('name'), code: form.get('code'), data_scope: scope,
      permissions: form.getAll('permissions'), custom_dept_ids: form.getAll('departments').map(Number) });
  }

  return <form className="form-stack" onSubmit={submit}>
    <Field label="角色名称"><input name="name" required maxLength={120} defaultValue={role?.name} /></Field>
    <Field label="角色编码"><input name="code" required maxLength={80} pattern="[a-z0-9][a-z0-9_\x2D]{0,79}" defaultValue={role?.code} /></Field>
    <Field label="经营数据范围"><select value={scope} onChange={(event) => setScope(event.target.value as DataScope)}>{Object.entries(dataScopes).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></Field>
    {scope === 'CUSTOM_DEPT' && <fieldset><legend>允许查看的部门</legend>
      {departments.length ? departments.map((item) => <label key={item.id} className="checkbox-option"><input type="checkbox" name="departments" value={item.id} defaultChecked={role?.custom_dept_ids.includes(item.id)} />{item.name}</label>) : <p className="muted">请先创建部门。</p>}
    </fieldset>}
    <fieldset><legend>操作权限</legend>{permissions.map((item) => <label key={item.code} className="checkbox-option">
      <input type="checkbox" name="permissions" value={item.code} defaultChecked={role?.permissions.includes(item.code)} />{item.name}
    </label>)}</fieldset>
    <div className="form-actions">{role && <Button onClick={onReset}>取消编辑</Button>}<Button type="submit" variant="primary" disabled={pending}>保存角色</Button></div>
  </form>;
}

function Users({ api, admin }: SectionProps) {
  const mutation = useMutation();
  const [roleRequired, setRoleRequired] = useState(false);
  const employees = useResource<Employee[]>(api, '/system/users', mutation.revision);
  const departments = useResource<Department[]>(api, admin ? '/system/depts' : null);
  const roles = useResource<Role[]>(api, admin ? '/system/roles' : null);

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const roleIds = form.getAll('role_ids').map(Number);
    setRoleRequired(roleIds.length === 0);
    if (!roleIds.length) return;
    void mutation.run(async () => {
      await api('/system/users', { method: 'POST', body: {
        username: form.get('username'), password: form.get('password'), dept_id: Number(form.get('dept_id')), role_ids: roleIds,
      } });
      element.reset();
    }, '企业用户已创建');
  }

  return <div className="organization-grid">
    <Panel title="企业用户"><ResourceState state={employees}>{(items) => items.length ? <ul className="workspace-list">
      {items.map((employee) => <li key={employee.id}><UsersRound size={17} aria-hidden="true" /><div>
        <span>{employee.username}</span><small>{departments.value?.find((dept) => dept.id === employee.dept_id)?.name ?? ''}</small>
      </div></li>)}
    </ul> : <p className="muted">尚未开通企业用户。</p>}</ResourceState></Panel>
    {admin && <Panel title="开通企业用户"><ResourceState state={departments}>{(depts) => <ResourceState state={roles}>{(roles) =>
      depts.length > 0 && roles.length > 0 ? <form className="form-stack" onSubmit={create}>
        <Field label="用户名"><input name="username" autoComplete="off" required maxLength={80} /></Field>
        <Field label="初始密码" hint="至少 8 个字符"><input type="password" name="password" autoComplete="new-password" required minLength={8} maxLength={256} /></Field>
        <Field label="所属部门"><select required name="dept_id"><option value="">请选择</option>{depts.map((dept) => <option key={dept.id} value={dept.id}>{dept.name}</option>)}</select></Field>
        <fieldset onChange={() => setRoleRequired(false)}><legend>企业角色</legend>{roles.map((role) => <label className="checkbox-option" key={role.id}><input type="checkbox" name="role_ids" value={role.id} />{role.name}</label>)}</fieldset>
        <Feedback {...mutation.result} error={roleRequired ? '请至少选择一个企业角色' : mutation.result.error} /><div className="form-actions"><Button variant="primary" type="submit" disabled={mutation.pending}>创建用户</Button></div>
      </form> : <p className="muted">请先建立部门并配置企业角色。</p>
    }</ResourceState>}</ResourceState></Panel>}
  </div>;
}
