import { KeyRound, LogIn } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Brand } from '../../components/Brand';
import { FormDrawer } from '../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../components/Controls';
import { type Api, errorMessage } from '../../lib/api';
import { ImLogin } from '../im/entry';

export type LoginResult = { access_token: string; must_change_password: boolean };

export function Login({ api, onLogin, notice, search = '' }: {
  api: Api; onLogin: (login: LoginResult) => void; notice?: string; search?: string;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setPending(true);
    setError(undefined);
    try {
      onLogin(await api<LoginResult>('/auth/login', {
        method: 'POST', body: { username: form.get('username'), password: form.get('password') },
      }));
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setPending(false);
    }
  }

  return <main className="login-page">
    <section className="login-card" aria-labelledby="login-title">
      <Brand />
      <div className="login-intro"><h1 id="login-title">登录工作台</h1><p>使用已开通的企业账号登录。</p></div>
      <form className="form-stack" onSubmit={submit}>
        <Field label="用户名"><input name="username" autoComplete="username" maxLength={80} required /></Field>
        <Field label="密码"><input name="password" type="password" autoComplete="current-password" maxLength={256} required /></Field>
        <Feedback error={error} message={notice} />
        <Button type="submit" variant="primary" disabled={pending}><LogIn size={16} aria-hidden="true" />{pending ? '正在登录…' : '登录'}</Button>
      </form>
      <ImLogin api={api} search={search} />
    </section>
  </main>;
}

export function ChangeInitialPassword({ api, onChanged, onCancel }: { api: Api; onChanged: () => void; onCancel: () => void }) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    if (form.get('new_password') !== form.get('confirm_password')) {
      setError('两次输入的新密码不一致');
      return;
    }
    setPending(true);
    setError(undefined);
    try {
      await api<void>('/auth/change-password', {
        method: 'POST', body: { old_password: form.get('old_password'), new_password: form.get('new_password') },
      });
      onChanged();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setPending(false);
    }
  }

  return <main className="login-page">
    <Brand />
    <FormDrawer title="修改初始密码" onDismiss={pending ? undefined : onCancel}>
      <p className="modal-context"><KeyRound size={16} aria-hidden="true" />修改密码后即可进入工作台。</p>
      <form className="form-stack" onSubmit={submit}>
        <Field label="初始密码"><input name="old_password" type="password" autoComplete="current-password" required /></Field>
        <Field label="新密码" hint="至少 8 个字符"><input name="new_password" type="password" autoComplete="new-password" minLength={8} maxLength={256} required /></Field>
        <Field label="确认新密码"><input name="confirm_password" type="password" autoComplete="new-password" minLength={8} maxLength={256} required /></Field>
        <Feedback error={error} />
        <div className="form-actions">
          <Button data-drawer-dismiss onClick={onCancel} disabled={pending}>返回登录</Button>
          <Button type="submit" variant="primary" disabled={pending}>{pending ? '正在保存…' : '保存密码'}</Button>
        </div>
      </form>
    </FormDrawer>
  </main>;
}
