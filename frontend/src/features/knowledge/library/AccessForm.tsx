import { useEffect, useRef, useState, type FormEvent } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { Profile } from '../../system/types';
import { documentOperation, useDocumentAccessLoss } from './access-loss';
import {
  accessNames, documentAccept, documentFileHint, documentPath, scopeNames, spacesPath, statusNames,
  type Access, type Acl, type FileStatus, type GrantOptions, type LibraryDocument,
  type LibraryTransfer, type Scope,
} from './api';

const initialAcl: Acl = {
  scope_type: 'USER', department_grants: [], user_grants: [], allow_download: true,
};

export function GrantFields({ api, spaceId, acl, setAcl, selfId, requireScope }: {
  api: Api; spaceId: number; acl: Acl; setAcl: (value: Acl) => void; selfId?: number; requireScope?: boolean;
}) {
  const [showPeople, setShowPeople] = useState(false);
  const withDepartments = acl.scope_type === 'DEPT' || acl.scope_type === 'COMBINED';
  const withPeople = acl.scope_type !== 'UNSET' && (showPeople || acl.user_grants.length > 0);
  const options = useResource<GrantOptions>(api, withDepartments || withPeople
    ? `${spacesPath}/${spaceId}/grant-options` : null);

  function setDepartment(id: number, selected: boolean, includeChildren = false) {
    const departmentGrants = acl.department_grants.filter((item) => item.dept_id !== id);
    if (selected) departmentGrants.push({ dept_id: id, include_children: includeChildren });
    setAcl({ ...acl, department_grants: departmentGrants });
  }

  return <>
    <Field label="文件授权范围"><select value={acl.scope_type} required={requireScope}
      onChange={(event) => setAcl({ ...acl, scope_type: event.target.value as Scope })}>
      {requireScope && <option value="UNSET" disabled>选择授权范围</option>}
      {(['USER', 'DEPT', 'COMPANY', 'COMBINED', 'UNSET'] as const).filter((scope) => !requireScope || scope !== 'UNSET').map((scope) =>
        <option key={scope} value={scope}>{scopeNames[scope]}</option>)}
    </select></Field>
    {withDepartments && <fieldset className="library-grants">
      <legend>授权部门</legend>
      <ResourceState state={options}>{({ departments }) => {
        const byId = new Map(departments.map((dept) => [dept.id, dept]));
        function departmentLabel(dept: GrantOptions['departments'][number]) {
          const names = [dept.name];
          let parent = dept.parent_id;
          while (parent !== null) {
            const row = byId.get(parent);
            if (!row) break;
            names.unshift(row.name);
            parent = row.parent_id;
          }
          return names.join(' / ');
        }
        return departments.length ? departments.map((dept) => {
          const grant = acl.department_grants.find((item) => item.dept_id === dept.id);
          const label = departmentLabel(dept);
          return <div className="library-grant-row" key={dept.id}>
            <label className="checkbox-option"><input type="checkbox" checked={!!grant}
              onChange={(event) => setDepartment(dept.id, event.target.checked)} />{label}</label>
            <label className="checkbox-option"><input type="checkbox" aria-label={`${label}含下级`}
              checked={grant?.include_children ?? false} disabled={!grant}
              onChange={(event) => setDepartment(dept.id, true, event.target.checked)} />含下级</label>
          </div>;
        }) : <p className="muted">暂无可选部门。</p>;
      }}</ResourceState>
    </fieldset>}
    {acl.scope_type !== 'UNSET' && !withPeople && <div>
      <Button onClick={() => setShowPeople(true)}>添加个人授权</Button>
    </div>}
    {withPeople && <fieldset className="library-grants">
      <legend>个人授权</legend>
      <ResourceState state={options}>{({ users }) => {
        const options = users.filter((person) => person.id !== selfId &&
          !acl.user_grants.some((grant) => grant.user_id === person.id));
        const names = new Map(users.map((person) => [person.id, person.username]));
        return <>
          {acl.user_grants.map((grant) => {
            const name = names.get(grant.user_id) ?? `账号 ${grant.user_id}`;
            return <div className="library-grant-row" key={grant.user_id}>
              <span>{name}</span>
              <select aria-label={`${name}的权限`} value={grant.access} onChange={(event) =>
                setAcl({ ...acl, user_grants: acl.user_grants.map((entry) => entry.user_id === grant.user_id
                  ? { ...entry, access: event.target.value as Access } : entry) })}>
                {Object.entries(accessNames).map(([access, label]) => <option key={access} value={access}>{label}</option>)}
              </select>
              <Button aria-label={`移除${name}的授权`} onClick={() =>
                setAcl({ ...acl, user_grants: acl.user_grants.filter((entry) => entry.user_id !== grant.user_id) })}>移除</Button>
            </div>;
          })}
          <Field label="添加人员"><select value="" disabled={!options.length} onChange={(event) =>
            setAcl({ ...acl, user_grants: [...acl.user_grants, { user_id: Number(event.target.value), access: 'READ' }] })}>
            <option value="">{options.length ? '选择人员' : '暂无其他人员'}</option>
            {options.map((person) => <option key={person.id} value={person.id}>{person.username}</option>)}
          </select></Field>
          <small className="muted">个人设置优先于公司和部门授权。</small>
        </>;
      }}</ResourceState>
    </fieldset>}
    <label className="checkbox-option"><input type="checkbox" checked={!acl.allow_download}
      onChange={(event) => setAcl({ ...acl, allow_download: !event.target.checked })} />仅在线带水印预览，禁止下载原件</label>
  </>;
}

export function activeAcl(acl: Acl): Acl {
  if (acl.scope_type === 'UNSET') return { ...acl, user_grants: [], department_grants: [] };
  const withDepartments = acl.scope_type === 'DEPT' || acl.scope_type === 'COMBINED';
  return { ...acl, department_grants: withDepartments ? acl.department_grants : [] };
}

export function UploadForm({ api, transfer, space, profile, onClose, onSaved }: {
  api: Api; transfer: LibraryTransfer; space: number; profile: Profile;
  onClose: () => void; onSaved: () => void;
}) {
  const [acl, setAcl] = useState(initialAcl);
  const [selfRead, setSelfRead] = useState(true);
  const [selfDiscover, setSelfDiscover] = useState(false);
  const request = useRef<AbortController | null>(null);
  const mutation = useMutation();
  useEffect(() => () => request.current?.abort(), []);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const file = form.get('file');
    if (!(file instanceof File)) return;
    const grants = activeAcl(acl);
    if (grants.scope_type !== 'UNSET') {
      const restrictedAccess = selfDiscover ? 'DISCOVER' : 'DENY';
      grants.user_grants = [...grants.user_grants, {
        user_id: profile.user_id, access: selfRead ? 'READ' : restrictedAccess,
      }];
    }
    const controller = new AbortController();
    request.current = controller;
    void mutation.run(async () => {
      await transfer.upload(space, file, {
        ...grants, version: String(form.get('version') ?? '').trim() || null,
        status: form.get('status') as FileStatus,
      }, controller.signal);
      if (!controller.signal.aborted) onSaved();
    }, '文件已上传');
  }

  return <FormDrawer title="上传文件" dirty={acl !== initialAcl || undefined} onDismiss={mutation.pending ? undefined : onClose}>
    <form className="form-stack" onSubmit={submit}>
      <Field label="选择文件" hint={documentFileHint}>
        <input name="file" type="file" accept={documentAccept} required />
      </Field>
      <div className="library-file-fields">
        <Field label="文件版本"><input name="version" maxLength={120} placeholder="留空表示版本不明" /></Field>
        <Field label="有效状态"><select name="status">
          {Object.entries(statusNames).map(([status, label]) => <option key={status} value={status}>{label}</option>)}
        </select></Field>
      </div>
      <GrantFields api={api} spaceId={space} acl={acl} setAcl={setAcl} selfId={profile.user_id} />
      {acl.scope_type !== 'UNSET' && <fieldset>
        <legend>上传人权限</legend>
        <label className="checkbox-option"><input type="checkbox" checked={selfRead}
          onChange={(event) => setSelfRead(event.target.checked)} />本人可阅读</label>
        {!selfRead && <label className="checkbox-option"><input type="checkbox" checked={selfDiscover}
          onChange={(event) => setSelfDiscover(event.target.checked)} />代传时仅能看到文件名</label>}
      </fieldset>}
      <Feedback {...mutation.result} />
      <div className="form-actions">
        <Button data-drawer-dismiss onClick={onClose} disabled={mutation.pending}>取消</Button>
        <Button type="submit" variant="primary" disabled={mutation.pending}>{mutation.pending ? '正在上传…' : '确认上传'}</Button>
      </div>
    </form>
  </FormDrawer>;
}

function EditAcl({ api, item, spaceId, value, onClose, onSaved, onAccessLost }: {
  api: Api; item: LibraryDocument; spaceId: number; value: Acl; onClose: () => void; onSaved: () => void;
  onAccessLost: (message: string) => void;
}) {
  const [acl, setAcl] = useState(value);
  const mutation = useMutation();

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void mutation.run(async () => {
      await documentOperation(() => api(`${documentPath(item.id)}/acl`, { method: 'PUT', body: activeAcl(acl) }), onAccessLost);
      onSaved();
    }, '授权已保存');
  }

  return <FormDrawer title="文件授权" dirty={acl !== value} onDismiss={mutation.pending ? undefined : onClose}>
    <form className="form-stack" onSubmit={submit}>
      <GrantFields api={api} spaceId={spaceId} acl={acl} setAcl={setAcl} />
      <Feedback {...mutation.result} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={mutation.pending}>取消</Button>
        <Button type="submit" variant="primary" disabled={mutation.pending}>保存授权</Button>
      </div>
    </form>
  </FormDrawer>;
}

export function EditAccessForm(props: {
  api: Api; item: LibraryDocument; onClose: () => void; onSaved: () => void;
  onAccessLost: (message: string) => void;
}) {
  const resource = useResource<Acl>(props.api, `${documentPath(props.item.id)}/acl`);
  useDocumentAccessLoss(resource, props.onAccessLost);
  const spaceId = props.item.space_id;
  if (spaceId == null) return null;
  return resource.value && !resource.error ? <EditAcl {...props} spaceId={spaceId} value={resource.value} />
    : <FormDrawer title="文件授权" onDismiss={props.onClose}>
        {resource.error ? <Feedback error={resource.error} /> : <p role="status">正在读取文件授权…</p>}
      </FormDrawer>;
}
