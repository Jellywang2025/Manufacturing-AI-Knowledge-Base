import { Button, Dropdown } from 'antd';
import { KeyRound, LogOut, UserRound } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Button as FormButton, Feedback, Field } from '../components/Controls';
import { FormDrawer, WorkbenchDrawer } from '../components/WorkbenchDrawer';
import type { Profile } from '../features/system/types';
import type { Api } from '../lib/api';
import { useMutation } from '../lib/use-resource';

export function PersonalMenu({ profile, api, onLogout }: { profile: Profile; api: Api; onLogout: () => void }) {
  const [drawer, setDrawer] = useState<'profile' | 'password'>();
  const logout = useMutation({ refreshNotificationsOnSuccess: false });
  const role = profile.is_fde_admin ? 'FDE 超管' : profile.role_names?.join('、') || '企业成员';

  return <>
    <Dropdown trigger={['click']} menu={{ items: [
      { key: 'profile', label: '个人信息', onClick: () => setDrawer('profile') },
      { key: 'password', label: '修改密码', icon: <KeyRound size={14} />, onClick: () => setDrawer('password') },
      { key: 'logout', label: '退出登录', icon: <LogOut size={14} />, disabled: logout.pending,
        onClick: () => void logout.run(async () => {
          await api('/auth/logout', { method: 'POST' });
          onLogout();
        }, '') },
    ] }}>
      <Button type="text" className="account-identity" icon={<UserRound size={16} />} aria-label="个人中心">
        <span>{profile.username}</span>
        {!profile.is_fde_admin && <small>{role}</small>}
      </Button>
    </Dropdown>
    {logout.result.error && <Feedback error={logout.result.error} />}
    {drawer === 'profile' && <WorkbenchDrawer title="个人信息" size="form" onDismiss={() => setDrawer(undefined)}>
      <dl className="summary-list">
        <div><dt>用户名</dt><dd>{profile.username}</dd></div>
        <div><dt>角色</dt><dd>{role}</dd></div>
      </dl>
    </WorkbenchDrawer>}
    {drawer === 'password' && <ChangePassword api={api} onClose={() => setDrawer(undefined)} onChanged={onLogout} />}
  </>;
}

function ChangePassword({ api, onClose, onChanged }: { api: Api; onClose: () => void; onChanged: () => void }) {
  const action = useMutation({ refreshNotificationsOnSuccess: false });
  const [validation, setValidation] = useState<string>();

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const old = String(data.get('old_password') ?? '');
    const next = String(data.get('new_password') ?? '');
    if (next !== data.get('confirmation')) {
      setValidation('两次输入的新密码不一致。');
      return;
    }
    setValidation(undefined);
    void action.run(async () => {
      await api('/auth/change-password', { method: 'POST', body: { old_password: old, new_password: next } });
      onChanged();
    }, '');
  }

  return <FormDrawer title="修改密码" onDismiss={action.pending ? undefined : onClose}>
    <form className="form-stack" onSubmit={submit} onInput={() => setValidation(undefined)}>
      <Field label="当前密码"><input name="old_password" type="password" autoComplete="current-password" required maxLength={256} /></Field>
      <Field label="新密码" hint="至少 8 个字符。"><input name="new_password" type="password" autoComplete="new-password"
        required minLength={8} maxLength={256} /></Field>
      <Field label="确认新密码"><input name="confirmation" type="password" autoComplete="new-password"
        required minLength={8} maxLength={256} /></Field>
      <p className="muted">保存成功后需要重新登录。</p>
      <Feedback error={validation ?? action.result.error} />
      <div className="form-actions">
        <FormButton data-drawer-dismiss disabled={action.pending}>取消</FormButton>
        <FormButton type="submit" variant="primary" disabled={action.pending}>保存密码</FormButton>
      </div>
    </form>
  </FormDrawer>;
}
