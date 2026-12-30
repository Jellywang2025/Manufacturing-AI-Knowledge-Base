import { Alert, Button, Card, Form, Input, InputNumber, Select, Space } from 'antd';
import { useRef, useState } from 'react';
import { GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../lib/api';
import { post, titleOf, type Connector, type Run, type Template } from './api';

type Choice = { connector_id: number; action: string };
type Submit = { order_no: string; steps: Choice[] };
type Grant = Choice & { max_amount: string; expires_at: string };
const required = [{ required: true, message: '请填写此项' }];

function StepFields({ index, connectors, templates }: { index?: number; connectors: Connector[]; templates: Template[] }) {
  const form = Form.useFormInstance();
  const relative = (field: string) => index === undefined ? field : [index, field];
  const absolute = (field: string) => index === undefined ? field : ['steps', index, field];
  const selected = Form.useWatch(absolute('connector_id'), form);
  const target = connectors.find((item) => item.id === selected);
  const actions = templates.find((item) => item.kind === target?.kind)?.actions ?? [];
  return <div className="external-actions-fields">
    <Form.Item name={relative('connector_id')} label="连接器" rules={required}>
      <Select options={connectors.map((item) => ({ value: item.id, label: item.name }))}
        onChange={() => form.setFieldValue(absolute('action'), undefined)} />
    </Form.Item>
    <Form.Item name={relative('action')} label="动作" rules={required}>
      <Select disabled={!target} options={actions.map((value) => ({ value, label: titleOf(value) }))} />
    </Form.Item>
  </div>;
}

type Props = { api: Api; connectors: Connector[]; templates: Template[]; close: () => void };
export function RunEditor({ api, connectors, templates, close, orderNo, saved }: Props & {
  orderNo?: string; saved: (run: Run) => void;
}) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Submit>();
  const key = useRef(crypto.randomUUID());
  return <GuardedDrawerForm<Submit> title="提交外部动作" form={form} onClosed={close}
    initialValues={{ order_no: orderNo ?? '', steps: [{} as Choice] }}
    onFinish={async (values) => {
      setError(undefined);
      const steps = values.steps.map((step) => ({
        ...step, connector_version: connectors.find((row) => row.id === step.connector_id)?.version,
      }));
      if (steps.some((step) => !step.connector_version)) {
        setError('连接器配置已变化，请重新选择');
        return false;
      }
      try {
        saved(await post<Run>(api, '/runs', { order_no: values.order_no, idempotency_key: key.current, steps }));
        return true;
      } catch (reason) {
        setError(errorMessage(reason));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} />}
    <Form.Item name="order_no" label="销售订单号" rules={required}><Input maxLength={120} /></Form.Item>
    <Form.List name="steps">
      {(fields, { add, remove, move }) => <Space direction="vertical" className="external-actions-stack">
        {fields.map((field, index) => <Card key={field.key} size="small" title={`步骤 ${index + 1}`}>
          <StepFields index={field.name} connectors={connectors} templates={templates} />
          <Space>
            <Button disabled={index === 0} onClick={() => move(index, index - 1)}>上移</Button>
            <Button disabled={index === fields.length - 1} onClick={() => move(index, index + 1)}>下移</Button>
            <Button disabled={fields.length === 1} onClick={() => remove(field.name)}>移除</Button>
          </Space>
        </Card>)}
        <Button disabled={fields.length >= 8} onClick={() => add()}>添加步骤</Button>
      </Space>}
    </Form.List>
  </GuardedDrawerForm>;
}

export function GrantEditor({ api, connectors, templates, close, saved }: Props & { saved: () => void }) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Grant>();
  return <GuardedDrawerForm<Grant> title="新增额度授权" form={form} onClosed={close}
    onFinish={async (values) => {
      const expires = new Date(values.expires_at);
      const target = connectors.find((item) => item.id === values.connector_id);
      if (!target || !Number.isFinite(expires.getTime()) || expires.getTime() <= Date.now()) {
        setError('请选择有效连接器，授权截止时间须晚于当前时间');
        return false;
      }
      setError(undefined);
      try {
        await post(api, '/grants', {
          ...values, expires_at: expires.toISOString(), connector_version: target.version, object_type: 'sales_order',
        });
        saved();
        return true;
      } catch (reason) {
        setError(errorMessage(reason));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} />}
    <StepFields connectors={connectors} templates={templates} />
    <Form.Item name="max_amount" label="单笔金额上限（元）" rules={required}>
      <InputNumber stringMode min="0" precision={6} />
    </Form.Item>
    <Form.Item name="expires_at" label="授权截止时间" rules={required}><Input type="datetime-local" /></Form.Item>
  </GuardedDrawerForm>;
}
