import { Plug, Save } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../components/Controls';
import { type Api, errorMessage } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import type { ModelSettings, Workspace } from './types';

const resource = '/system/settings/model';

export function SystemSettings({ api, workspace }: { api: Api; workspace?: Workspace }) {
  const [revision, setRevision] = useState(0);
  const [pending, setPending] = useState<'save' | 'test'>();
  const [result, setResult] = useState<{ error?: string; message?: string }>({});
  const [replaceKey, setReplaceKey] = useState(false);
  const [clearKey, setClearKey] = useState(false);
  const settings = useResource<ModelSettings>(api, workspace ? resource : null, revision);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const apiKey = String(form.get('api_key'));
    const body = { base_url: form.get('base_url'), model_name: form.get('model_name'),
      ...(apiKey || clearKey ? { api_key: apiKey } : {}),
    };
    setPending('save');
    setResult({});
    try {
      await api<void>(resource, { method: 'PUT', body });
      setReplaceKey(false);
      setClearKey(false);
      setRevision((value) => value + 1);
      setResult({ message: '模型设置已保存' });
    } catch (error) {
      setResult({ error: errorMessage(error) });
    } finally {
      setPending(undefined);
    }
  }

  async function testConnection() {
    setPending('test');
    setResult({});
    try {
      const connection = await api<{ success: boolean }>(`${resource}/test`, { method: 'POST' });
      setResult(connection.success ? { message: '模型服务连接成功' } : { error: '模型服务连接失败，请检查已保存的地址和凭据' });
    } catch (error) {
      setResult({ error: errorMessage(error) });
    } finally {
      setPending(undefined);
    }
  }

  return <div className="page-stack">
    <div className="page-heading"><h1>系统设置</h1>{workspace && <p>{workspace.name}</p>}</div>
    <Panel title="大模型服务">
      {workspace ? <ResourceState state={settings}>{(current) => <>
        <dl className="summary-list">
          <div><dt>配置来源</dt><dd>{current.source === 'workspace' ? '工作空间配置' : '部署默认配置'}</dd></div>
          <div><dt>当前 API Key</dt><dd className="code-text">{current.api_key_masked || '未设置'}</dd></div>
        </dl>
        <form key={revision} className="form-stack settings-form" onSubmit={save}>
          <Field label="服务地址"><input name="base_url" type="url" required defaultValue={current.base_url} placeholder="https://模型服务地址/v1" maxLength={2048} /></Field>
          <Field label="模型名称"><input name="model_name" required defaultValue={current.model_name} maxLength={160} /></Field>
          <Field label="更新 API Key" hint="留空保留当前凭据"><input type="password" name="api_key" autoComplete="off" maxLength={4096}
            onChange={(event) => { setReplaceKey(!!event.target.value); if (event.target.value) setClearKey(false); }} /></Field>
          {current.api_key_masked && <label className="checkbox-option"><input type="checkbox" name="clear_key" checked={clearKey} disabled={replaceKey}
            onChange={(event) => setClearKey(event.target.checked)} />清除 API Key</label>}
          <div className="form-actions">
            <Button onClick={testConnection} disabled={!!pending}><Plug size={15} aria-hidden="true" />{pending === 'test' ? '正在测试…' : '测试已保存的连接'}</Button>
            <Button variant="primary" type="submit" disabled={!!pending}><Save size={15} aria-hidden="true" />{pending === 'save' ? '正在保存…' : '保存设置'}</Button>
          </div>
        </form>
      </>}</ResourceState> : <p className="muted">请先在「组织与权限」建立企业工作空间。</p>}
      <Feedback {...result} />
    </Panel>
  </div>;
}
