import { Dropdown } from 'antd';
import { Building2, Plus } from 'lucide-react';
import { useState, type FormEvent, type ReactNode } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { Button, Feedback, Field, Panel, ResourceState } from '../../components/Controls';
import { ConfirmDialog, FormDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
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

type SectionProps = {
  api: Api; admin: boolean; profile: Profile;
  status: RecordStatus | null; setStatus: (status: RecordStatus) => void;
};

export function Organization({ api, profile, workspace, workspaces, onWorkspaceCreated }: {
  api: Api; profile: Profile; workspace?: Workspace; workspaces: Workspace[]; onWorkspaceCreated: (workspace: Workspace) => void;
}) {
  const [search, update, setParams] = useOptionalSearch();
  const admin = profile.is_fde_admin;
  const permissions = new Set(profile.permissions);
  const visible = sections.filter(({ id }) => id === 'workspaces' || admin
    || (id === 'departments' && (permissions.has('system:dept:read') || permissions.has('system:dept:create')))
    || (id === 'roles' && permissions.has('system:role:read'))
    || (id === 'users' && permissions.has('system:user:read'))
    || (id === 'audit' && permissions.has('system:audit:read')));
  const section = visible.find(({ id }) => id === search.get('section'))?.id ?? 'workspaces';
  function recordStatus(id: 'departments' | 'roles' | 'users', workspaceId: number): Pick<SectionProps, 'status' | 'setStatus'> {
    const key = `org.${workspaceId}.${id}.status`;
    const values = search.getAll(key);
    const status = values.length === 0 ? '' : values.length === 1 && isRecordStatus(values[0]) ? values[0] : null;
    return {
      status,
      setStatus(value) {
        const next = new URLSearchParams(search);
        if (value) next.set(key, value); else next.delete(key);
        setParams(next, { replace: false });
      },
    };
  }
  const props = { api, admin, profile };
  let content: ReactNode;
  if (section === 'workspaces') content = <Workspaces api={api} admin={admin} workspaces={workspaces} selected={workspace?.id} onCreated={onWorkspaceCreated} />;
  else if (!workspace) content = <section className="panel empty-panel"><p>请先建立企业工作空间，再配置组织和权限。</p></section>;
  else if (section === 'departments') content = <Departments key={workspace.id} {...props} {...recordStatus(section, workspace.id)} />;
  else if (section === 'roles') content = <Roles key={workspace.id} {...props} {...recordStatus(section, workspace.id)} />;
  else if (section === 'users') content = <Users key={workspace.id} {...props} {...recordStatus(section, workspace.id)} />;
  else if (section === 'tokens') content = <TokensPanel key={workspace.id} api={api} />;
  else content = <AuditPanel key={workspace.id} api={api} />;

  return <div className="page-stack">
    <div className="page-heading"><h1>组织与权限</h1>{workspace && <p>{workspace.name}</p>}</div>
    <nav className="section-nav" aria-label="组织与权限栏目">
      {visible.map(({ id, label }) => <Button key={id} aria-pressed={section === id}
        onClick={() => update('section', id === 'workspaces' ? undefined : id)}>{label}</Button>)}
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

function Departments({ api, admin, profile, status, setStatus }: SectionProps) {
  const canRead = admin || profile.permissions.includes('system:dept:read');
  const canCreate = admin || profile.permissions.includes('system:dept:create');
  const mutation = useMutation();
  const [selected, setSelected] = useState<Department>();
  const [editor, setEditor] = useState<Department | 'new'>();
  const [change, setChange] = useState<LifecycleChange>();
  const [revision, setRevision] = useState(0);
  const departments = useResource<Department[]>(api, canRead && status !== null ? lifecyclePath('/system/depts', status) : null, revision);
  const directory = useResource<Department[]>(api, canRead && status ? '/system/depts' : null, revision);
  const parentOptions = status ? directory : departments;
  const current = departments.value?.find((item) => item.id === selected?.id);
  const children = useResource<Department[]>(api, current ? `/system/depts/${current.id}/descendants` : null, revision);
  const editing = typeof editor === 'object' ? editor : undefined;
  const reload = () => setRevision((value) => value + 1);

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await api(editing ? `/system/depts/${editing.id}` : '/system/depts', {
        method: editing ? 'PUT' : 'POST', body: { name: form.get('name'), parent_id: Number(form.get('parent_id')) || null },
      });
      setEditor(undefined);
      reload();
    }, editing ? '部门已更新' : '部门已创建');
  }

  return <div className="page-stack">
    {canCreate && <div className="form-actions"><Button variant="primary" onClick={() => setEditor('new')}>新建部门</Button></div>}
    {canRead && <Panel title="部门树">
      <LifecycleFilter label="部门状态" value={status} onChange={setStatus} />
      <ResourceState state={departments}>{(items) => <BusinessTable id="departments" rows={items} rowKey="id" onRefresh={reload} columns={[
        { title: '部门名称', dataIndex: 'name', render: (_, item) => <Button aria-pressed={item.id === selected?.id}
          onClick={() => setSelected(item)}>{item.name}</Button> },
        { title: '上级部门', dataIndex: 'parent_id', render: (_, item) => parentOptions.value?.find(({ id }) => id === item.parent_id)?.name ?? '—' },
        { title: '状态', key: 'status', render: (_, item) => lifecycleLabel(item) },
        { title: '操作', key: 'actions', hideInTable: !admin, fixed: 'right', render: (_, item) =>
          <RecordActions name={item.name} item={item} path={`/system/depts/${item.id}`} edit={() => setEditor(item)} change={setChange} /> },
      ]} />}</ResourceState>
      {current && <div className="department-details"><h3>{current.name}的下级部门</h3>
        <ResourceState state={children}>{(items) => items.length ? <ul className="detail-list">{items.map((item) => <li key={item.id}>{item.name}</li>)}</ul> : <p className="muted">该部门没有下级部门。</p>}</ResourceState>
      </div>}
    </Panel>}
    {editor && <FormDrawer title={editing ? '编辑部门' : '新建部门'} onDismiss={mutation.pending ? undefined : () => setEditor(undefined)}>
      <form className="form-stack" onSubmit={create}>
      <Field label="部门名称"><input name="name" required maxLength={120} defaultValue={editing?.name} /></Field>
      {canRead ? <ResourceState state={parentOptions}>{(parents) => <Field label="上级部门"><select name="parent_id" defaultValue={editing?.parent_id ?? ''}>
        <option value="">无上级部门</option>{parents.filter((item) => item.id !== editing?.id &&
          !item.ancestors.split(',').includes(String(editing?.id)) && (item.is_active !== false || item.id === editing?.parent_id))
          .map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></Field>}</ResourceState>
        : <p className="muted">当前权限可创建一级部门。</p>}
      <Feedback error={mutation.result.error} /><div className="form-actions"><Button data-drawer-dismiss>取消</Button>
        <Button variant="primary" type="submit" disabled={mutation.pending || (canRead && !parentOptions.value)}>{editing ? '保存部门' : '创建部门'}</Button></div>
    </form></FormDrawer>}
    {change && <RecordLifecycle api={api} change={change} close={() => setChange(undefined)} changed={reload} />}
    {!editor && <Feedback message={mutation.result.message} />}
  </div>;
}

const lifecycleNames = { enable: '启用', disable: '停用', delete: '删除', kick: '强制退出' };
type LifecycleChange = { operation: keyof typeof lifecycleNames; path: string; name: string };
type RecordStatus = '' | 'active' | 'disabled' | 'deleted';

function isRecordStatus(value: string): value is Exclude<RecordStatus, ''> {
  return value === 'active' || value === 'disabled' || value === 'deleted';
}

function lifecyclePath(path: string, status: RecordStatus) {
  return status ? `${path}?status=${status}` : path;
}

function LifecycleFilter({ label, value, onChange }: {
  label: string; value: RecordStatus | null; onChange: (value: RecordStatus) => void;
}) {
  return <><Field label={label}><select value={value ?? 'invalid'} aria-invalid={value === null || undefined}
    onChange={(event) => {
      const next = event.currentTarget.value;
      if (next === '' || isRecordStatus(next)) onChange(next);
    }}>
    {value === null && <option value="invalid" disabled>请选择有效状态</option>}
    <option value="">未删除</option><option value="active">已启用</option>
    <option value="disabled">已停用</option><option value="deleted">已删除</option>
  </select></Field>{value === null && <Feedback error={`${label}筛选无效，请重新选择。`} />}</>;
}

function lifecycleLabel(item: { is_active?: boolean; deleted_at?: string | null }) {
  return item.deleted_at ? '已删除' : item.is_active === false ? '已停用' : '已启用';
}

function RecordActions({ name, item, path, edit, change, resetPassword }: {
  name: string; item: { is_active?: boolean; deleted_at?: string | null }; path: string;
  edit: () => void; change: (action: LifecycleChange) => void; resetPassword?: () => void;
}) {
  if (item.deleted_at) return null;
  const lifecycle: LifecycleChange['operation'] = item.is_active === false ? 'enable' : 'disable';
  const menu = (operation: LifecycleChange['operation']) => ({
    key: operation, label: lifecycleNames[operation], onClick: () => change({ operation, path, name }),
  });
  return <div className="list-actions">
    <Button aria-label={`编辑${name}`} onClick={edit}>编辑</Button>
    <Dropdown trigger={['click']} menu={{ items: [menu(lifecycle),
      ...(resetPassword ? [{ key: 'password', label: '重置密码', onClick: resetPassword }, menu('kick')] : []), menu('delete'),
    ] }}><Button aria-label={`${name}更多操作`}>更多</Button></Dropdown>
  </div>;
}

function RecordLifecycle({ api, change, close, changed }: {
  api: Api; change: LifecycleChange; close: () => void; changed: () => void;
}) {
  const action = useMutation();
  const label = lifecycleNames[change.operation];
  return <ConfirmDialog title={`${label}${change.name}`} onDismiss={action.pending ? undefined : close}>
    <p>确认{label}「{change.name}」？</p>
    <Feedback error={action.result.error} />
    <div className="form-actions">
      <Button onClick={close} disabled={action.pending}>取消</Button>
      <Button variant="danger" disabled={action.pending} onClick={() => void action.run(async () => {
        await api(change.operation === 'delete' ? change.path : `${change.path}/${change.operation}`, {
          method: change.operation === 'delete' ? 'DELETE' : 'POST',
        });
        changed();
        close();
      }, '')}>确认{label}</Button>
    </div>
  </ConfirmDialog>;
}

function Roles({ api, admin, status, setStatus }: SectionProps) {
  const mutation = useMutation();
  const [editor, setEditor] = useState<Role | 'new'>();
  const [change, setChange] = useState<LifecycleChange>();
  const [revision, setRevision] = useState(0);
  const reload = () => setRevision((value) => value + 1);
  const edit = typeof editor === 'object' ? editor : undefined;
  const roles = useResource<Role[]>(api, status !== null ? lifecyclePath('/system/roles', status) : null, revision);
  const departments = useResource<Department[]>(api, admin ? '/system/depts' : null);
  const permissions = useResource<Permission[]>(api, admin ? '/system/permissions' : null);

  return <div className="page-stack">
    {admin && <div className="form-actions"><Button variant="primary" onClick={() => setEditor('new')}>新建角色</Button></div>}
    <Panel title="企业角色"><LifecycleFilter label="角色状态" value={status} onChange={setStatus} />
      <ResourceState state={roles}>{(items) => <BusinessTable id="roles" rows={items} rowKey="id"
      onRefresh={reload} columns={[
        { title: '角色名称', dataIndex: 'name', ellipsis: true },
        { title: '经营数据范围', dataIndex: 'data_scope', render: (_, role) => dataScopes[role.data_scope] },
        { title: '操作权限', key: 'permissions', render: (_, role) => `${role.permissions.length} 项` },
        { title: '状态', key: 'status', render: (_, role) => lifecycleLabel(role) },
        { title: '操作', key: 'actions', hideInTable: !admin, fixed: 'right', render: (_, role) =>
          <RecordActions name={role.name} item={role} path={`/system/roles/${role.id}`} edit={() => setEditor(role)} change={setChange} /> },
      ]} />}</ResourceState></Panel>
    {admin && editor && <FormDrawer title={edit ? '编辑角色' : '新建角色'} onDismiss={mutation.pending ? undefined : () => setEditor(undefined)}>
      <ResourceState state={departments}>{(depts) => <ResourceState state={permissions}>{(items) =>
        <RoleForm key={edit?.id ?? 'new'} role={edit} departments={depts} permissions={items} pending={mutation.pending} onSave={(body) => void mutation.run(async () => {
          await api(edit ? `/system/roles/${edit.id}` : '/system/roles', { method: edit ? 'PUT' : 'POST', body });
          setEditor(undefined);
          reload();
        }, '角色与权限已保存')} />
      }</ResourceState>}</ResourceState>
      <Feedback error={mutation.result.error} />
    </FormDrawer>}
    {change && <RecordLifecycle api={api} change={change} close={() => setChange(undefined)} changed={reload} />}
    {!editor && <Feedback message={mutation.result.message} />}
  </div>;
}

function RoleForm({ role, departments, permissions, pending, onSave }: {
  role?: Role; departments: Department[]; permissions: Permission[]; pending: boolean;
  onSave: (body: object) => void;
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
    <div className="form-actions"><Button data-drawer-dismiss disabled={pending}>取消</Button>
      <Button type="submit" variant="primary" disabled={pending}>保存角色</Button></div>
  </form>;
}

function Users({ api, admin, profile, status, setStatus }: SectionProps) {
  const mutation = useMutation();
  const [roleRequired, setRoleRequired] = useState(false);
  const [editor, setEditor] = useState<Employee | 'new'>();
  const [password, setPassword] = useState<Employee>();
  const [change, setChange] = useState<LifecycleChange>();
  const [revision, setRevision] = useState(0);
  const reload = () => setRevision((value) => value + 1);
  const edit = typeof editor === 'object' ? editor : undefined;
  const employees = useResource<Employee[]>(api, status !== null ? lifecyclePath('/system/users', status) : null, revision);
  const departments = useResource<Department[]>(api, admin ? '/system/depts' : null);
  const roles = useResource<Role[]>(api, admin ? '/system/roles' : null);

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const roleIds = form.getAll('role_ids').map(Number);
    setRoleRequired(!edit && roleIds.length === 0);
    if (!edit && !roleIds.length) return;
    void mutation.run(async () => {
      await api(edit ? `/system/users/${edit.id}` : '/system/users', { method: edit ? 'PUT' : 'POST', body: {
        username: form.get('username'), display_name: String(form.get('display_name') ?? '').trim() || null,
        ...(!edit ? { password: form.get('password') } : {}), dept_id: Number(form.get('dept_id')), role_ids: roleIds,
      } });
      setEditor(undefined);
      reload();
    }, edit ? '企业用户已更新' : '企业用户已创建');
  }

  return <div className="page-stack">
    {admin && <div className="form-actions"><Button variant="primary" onClick={() => {
      setRoleRequired(false);
      setEditor('new');
    }}>开通企业用户</Button></div>}
    <Panel title="企业用户"><LifecycleFilter label="用户状态" value={status} onChange={setStatus} />
      <ResourceState state={employees}>{(items) => <BusinessTable id="employees" rows={items} rowKey="id"
      onRefresh={reload} columns={[
        { title: '用户名', dataIndex: 'username', ellipsis: true },
        { title: '姓名', dataIndex: 'display_name', ellipsis: true },
        { title: '部门', key: 'department', render: (_, item) => departments.value?.find((dept) => dept.id === item.dept_id)?.name ?? '—' },
        { title: '角色', key: 'roles', render: (_, item) => item.role_names?.join('、') || '—' },
        { title: '经营数据范围', key: 'scopes', render: (_, item) => item.data_scopes?.map((scope) => dataScopes[scope]).join('、') || '—' },
        { title: '状态', key: 'status', render: (_, item) => lifecycleLabel(item) },
        { title: '操作', key: 'actions', hideInTable: !admin, fixed: 'right', render: (_, item) => item.id !== profile.user_id &&
          <RecordActions name={item.display_name || item.username} item={item} path={`/system/users/${item.id}`}
            edit={() => setEditor(item)} change={setChange} resetPassword={() => setPassword(item)} /> },
      ]} />}</ResourceState></Panel>
    {admin && editor && <FormDrawer title={edit ? '编辑企业用户' : '开通企业用户'} onDismiss={mutation.pending ? undefined : () => setEditor(undefined)}>
      <ResourceState state={departments}>{(depts) => <ResourceState state={roles}>{(available) =>
      depts.length > 0 && (edit || available.length > 0) ? <form className="form-stack" onSubmit={create}>
        <Field label="用户名"><input name="username" autoComplete="off" required maxLength={80} defaultValue={edit?.username} /></Field>
        <Field label="姓名"><input name="display_name" maxLength={120} defaultValue={edit?.display_name ?? ''} /></Field>
        {!edit && <Field label="初始密码" hint="至少 8 个字符"><input type="password" name="password" autoComplete="new-password"
          required minLength={8} maxLength={256} /></Field>}
        <Field label="所属部门"><select required name="dept_id" defaultValue={edit?.dept_id ?? ''}>
          <option value="">请选择</option>{depts.filter((dept) => dept.is_active !== false || dept.id === edit?.dept_id)
            .map((dept) => <option key={dept.id} value={dept.id}>{dept.name}</option>)}</select></Field>
        <fieldset onChange={() => setRoleRequired(false)}><legend>企业角色</legend>
          {available.filter((role) => role.is_active !== false || edit?.role_ids.includes(role.id)).map((role) =>
            <label className="checkbox-option" key={role.id}><input type="checkbox" name="role_ids" value={role.id}
              defaultChecked={edit?.role_ids.includes(role.id)} />{role.name}</label>)}
        </fieldset>
        <Feedback error={!edit && roleRequired ? '请至少选择一个企业角色' : mutation.result.error} />
        <div className="form-actions"><Button data-drawer-dismiss disabled={mutation.pending}>取消</Button>
          <Button variant="primary" type="submit" disabled={mutation.pending}>{edit ? '保存用户' : '创建用户'}</Button></div>
      </form> : <p className="muted">请先建立部门并配置企业角色。</p>
    }</ResourceState>}</ResourceState></FormDrawer>}
    {change && <RecordLifecycle api={api} change={change} close={() => setChange(undefined)} changed={reload} />}
    {password && <ResetPassword api={api} employee={password} close={() => setPassword(undefined)} />}
    {!editor && <Feedback message={mutation.result.message} />}
  </div>;
}

function ResetPassword({ api, employee, close }: { api: Api; employee: Employee; close: () => void }) {
  const action = useMutation();
  return <FormDrawer title="重置密码" onDismiss={action.pending ? undefined : close}>
    <form className="form-stack" onSubmit={(event) => {
      event.preventDefault();
      const body = { new_password: new FormData(event.currentTarget).get('password') };
      void action.run(async () => {
        await api(`/system/users/${employee.id}/reset-password`, { method: 'POST', body });
        close();
      }, '');
    }}>
      <p>{employee.display_name || employee.username} 当前会话将失效，下次登录需修改密码。</p>
      <Field label="临时密码" hint="至少 8 个字符"><input name="password" type="password" autoComplete="new-password"
        required minLength={8} maxLength={256} /></Field>
      <Feedback error={action.result.error} />
      <div className="form-actions"><Button data-drawer-dismiss disabled={action.pending}>取消</Button>
        <Button variant="danger" type="submit" disabled={action.pending}>确认重置</Button></div>
    </form>
  </FormDrawer>;
}
