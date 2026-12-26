import { type FormEvent } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { spacesPath, type Person, type Space } from './api';

type Membership = { name: string; member_ids: number[]; revision?: string };

export function SpaceForm({ api, space, onClose, onSaved }: {
  api: Api; space?: Space; onClose: () => void; onSaved: (space: Space) => void;
}) {
  const path = space ? `${spacesPath}/${space.id}` : spacesPath;
  const directory = useResource<Person[]>(api, '/knowledge/member-options');
  const members = useResource<Membership>(api, space ? `${path}/members` : null);
  const mutation = useMutation();

  function submit(event: FormEvent<HTMLFormElement>, revision?: string) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutation.run(async () => {
      const saved = await api<Space>(path, {
        method: space ? 'PUT' : 'POST',
        body: { name: form.get('name'), member_ids: form.getAll('member_ids').map(Number), revision },
      });
      onSaved(saved);
    }, '资料空间已保存');
  }

  return <FormDrawer title={space ? '编辑资料空间' : '新建资料空间'} onDismiss={mutation.pending ? undefined : onClose}>
    <ResourceState state={directory}>{(people) =>
      <ResourceState state={space ? members : { value: { name: '', member_ids: [] } }}>{(membership) =>
        <form className="form-stack" onSubmit={(event) => submit(event, membership.revision)}>
          <Field label="空间名称"><input name="name" maxLength={120} required defaultValue={membership.name} /></Field>
          <fieldset className="library-grants"><legend>空间成员</legend>
            {people.length ? people.map((person) => <label className="checkbox-option" key={person.id}>
              <input type="checkbox" name="member_ids" value={person.id}
                defaultChecked={membership.member_ids.includes(person.id)} />{person.username}
            </label>) : <p className="muted">暂无企业账号。</p>}
          </fieldset>
          <Feedback {...mutation.result} />
          <div className="form-actions">
            <Button data-drawer-dismiss onClick={onClose} disabled={mutation.pending}>取消</Button>
            <Button type="submit" variant="primary" disabled={mutation.pending}>保存空间</Button>
          </div>
        </form>
      }</ResourceState>
    }</ResourceState>
  </FormDrawer>;
}
