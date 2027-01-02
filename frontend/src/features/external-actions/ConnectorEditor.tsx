import { Alert, Form, Input, InputNumber, Select } from 'antd';
import { useState } from 'react';
import { GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../lib/api';
import { root, type ConnectorDetail, type Template } from './api';

type Values = {
  code: string; name: string; kind: string;
  settings: Record<string, string | number | undefined> & { field_map?: Record<string, string> };
  credentials?: Record<string, string | undefined>;
};
const labels: Record<string, string> = {
  app_id: '应用 ID', base_id: '多维表格应用标识', table_id: '数据表 ID',
  datasource_id: '入站数据源 ID', fingerprint_field: '来源水印字段', external_key_field: '外部单号字段',
  base_url: '目标网关 HTTPS 地址', account_id: '账套 / 组织 / 平台模板标识',
  form_id: '草稿表单标识', target_id: '目标用户 / 审批定义 / 通知操作标识',
  app_secret: '应用密钥', username: '目标授权身份', token: '目标访问令牌',
  evidence_url: '权限与回执网关 HTTPS 地址', evidence_token: '证据网关访问令牌',
};
const businessFields = { order_no: '订单号', amount: '订单金额', contract_no: '合同号' };
const required = [{ required: true, message: '请填写此项' }];

function schema(template: Template | undefined) {
  if (!template || !template.executable) return { config: [], secrets: [] };
  switch (template.kind) {
    case 'feishu_bitable':
      return { config: ['app_id', 'base_id', 'table_id', 'datasource_id', 'fingerprint_field', 'external_key_field', 'evidence_url'],
        secrets: ['app_secret', 'evidence_token'] };
    case 'kingdee':
      return { config: ['base_url', 'account_id', 'form_id', 'external_key_field'],
        secrets: ['app_id', 'app_secret', 'username'] };
    case 'wecom':
    case 'dingtalk':
    case 'feishu_approval':
      return { config: ['app_id', 'account_id', 'target_id', 'evidence_url'], secrets: ['app_secret', 'evidence_token'] };
    default:
      return { config: ['base_url', 'target_id'], secrets: ['token'] };
  }
}

export function ConnectorEditor({ api, templates, item, onSaved, onClosed }: {
  api: Api; templates: Template[]; item?: ConnectorDetail; onSaved: (id: number) => void; onClosed: () => void;
}) {
  const [form] = Form.useForm<Values>();
  const kind = Form.useWatch('kind', form) ?? item?.kind;
  const template = templates.find((entry) => entry.kind === kind);
  const [error, setError] = useState<string>();
  const { config, secrets } = schema(template);
  return <GuardedDrawerForm<Values> form={form} title={item ? '编辑连接器' : '新建连接器'}
    initialValues={item} onClosed={onClosed} onFinish={async (values) => {
      setError(undefined);
      const configured = values.settings;
      const settings = {
        ...Object.fromEntries(config.map((key) => [key, configured[key]])),
        field_map: Object.fromEntries(Object.entries(configured.field_map ?? {}).filter(([, value]) => value?.trim())),
      };
      const supplied = Object.fromEntries(secrets.flatMap((key) => {
        const value = values.credentials?.[key];
        return value?.trim() ? [[key, value]] : [];
      }));
      if (Object.keys(supplied).length > 0 && Object.keys(supplied).length !== secrets.length) {
        setError('请填写此次更换所需的全部凭据项');
        return false;
      }
      try {
        const saved = await api<ConnectorDetail>(root + (item ? `/connectors/${item.id}` : '/connectors'), {
          method: item ? 'PUT' : 'POST',
          body: item ? { name: values.name, version: item.version, settings,
            ...(Object.keys(supplied).length ? { credentials: supplied } : {}) }
            : { code: values.code, kind: values.kind, name: values.name, settings, credentials: supplied },
        });
        onSaved(saved.id);
        return true;
      } catch (reason) {
        setError(errorMessage(reason));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} />}
    {!item && <><Form.Item name="kind" label="平台模板" rules={required}>
      <Select onChange={(value: string) => form.setFieldValue('settings', {
        field_map: templates.find((entry) => entry.kind === value)?.preset ?? {},
      })} options={templates.map((entry) => ({ value: entry.kind,
        label: entry.name + (entry.executable ? '' : ' · 预览绑定') }))} />
    </Form.Item>
    <Form.Item name="code" label="连接器编码" rules={[...required, { pattern: /^[a-z0-9][a-z0-9_-]{0,79}$/, message: '请输入小写字母、数字或连字符' }]}>
      <Input maxLength={80} />
    </Form.Item></>}
    <Form.Item name="name" label="名称" rules={required}><Input maxLength={120} /></Form.Item>
    {template && <>
      {!template.executable && <Alert showIcon type="info" message="此模板可预览和保存字段绑定" />}
      {config.map((key) => <Form.Item preserve={false} key={key} name={['settings', key]} label={labels[key]} rules={required}>
        {key === 'datasource_id' ? <InputNumber min={1} precision={0} /> : <Input maxLength={key.endsWith('_url') ? 400 : 120} />}
      </Form.Item>)}
      {secrets.map((key) => <Form.Item preserve={false} key={key} name={['credentials', key]} label={labels[key]}
        rules={item ? [] : required}>
        <Input.Password maxLength={512} autoComplete="new-password" placeholder={item ? '留空保留已保存的值' : undefined} />
      </Form.Item>)}
      {Object.entries(businessFields).map(([field, label]) => <Form.Item key={field}
        name={['settings', 'field_map', field]} label={`${label}对应的目标字段`} rules={field === 'contract_no' ? [] : required}>
        <Input maxLength={120} />
      </Form.Item>)}
    </>}
  </GuardedDrawerForm>;
}
