import { Alert, Button, Card, Form, Input, InputNumber, Select, Space, Typography } from 'antd';
import { useRef, useState } from 'react';
import { GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { modes, post, root, titleOf, type Connector, type Control, type Page, type Run, type Template } from './api';

type Selection = Pick<Connector, 'id' | 'version' | 'name' | 'kind' | 'target_label'> & { verified?: boolean };
export type Choice = { target: Selection; action: string };
type Submit = { order_no: string; as_of?: string; steps: Choice[] };
type Grant = Choice & { max_amount: string; expires_at: string };
const required = [{ required: true, message: '请填写此项' }];
const PAGE_SIZE = 20;

function replayTime(value: string | undefined) {
  const time = value ? Date.parse(value) : NaN;
  return time <= Date.now() ? new Date(time).toISOString() : undefined;
}

export async function confirmedSteps(api: Api, choices: Choice[], asOf?: string) {
  const query = asOf ? '?' + new URLSearchParams({ as_of: asOf }) : '';
  return Promise.all(choices.map(async ({ target, action }) => {
    try {
      const latest = await api<Connector>(`${root}/connectors/${target.id}/selection${query}`);
      if (latest.id === target.id && latest.version === target.version && latest.kind === target.kind
        && latest.name === target.name && latest.target_label === target.target_label
        && (!asOf || latest.verified === target.verified)) {
        return { connector_id: target.id, connector_version: target.version, action };
      }
    } catch {
      throw new Error('所选连接器无法核对，请重新搜索并确认目标');
    }
    throw new Error('所选连接器版本已变化，请重新选择并确认目标');
  }));
}

function label(row: Selection, historical: boolean) {
  return [row.name, `版本 ${row.version}`, row.target_label, historical && !row.verified ? '当时未启用' : ''].filter(Boolean).join(' · ');
}

function ConnectorChoice({ api, value, onChange, replay, asOf }: {
  api: Api; value?: Selection; onChange?: (row: Selection) => void; replay?: boolean; asOf?: string;
}) {
  const [keyword, setKeyword] = useState('');
  const [page, setPage] = useState(0);
  const query = new URLSearchParams({ status: 'enabled', limit: String(PAGE_SIZE), offset: String(page * PAGE_SIZE), q: keyword });
  if (asOf) {
    query.delete('status');
    query.set('as_of', asOf);
  }
  const data = useResource<Page<Connector>>(api, replay && !asOf ? null : `${root}/connectors?${query}`, 0, false, true);
  const rows = data.error ? [] : data.value?.items ?? [];
  const current = value && rows.find((row) => row.id === value.id);
  const identity = (row: Selection) => `${row.id}/${row.version}`;
  return <Space direction="vertical" className="external-actions-stack">
    <Select aria-label="连接器" showSearch filterOption={false} searchValue={keyword} loading={data.pending && (!replay || Boolean(asOf))}
      disabled={replay && !asOf} placeholder={replay && !asOf ? '请先填写回放截止时间' : '搜索连接器名称或编码'}
      value={value ? { value: identity(value), label: label(value, Boolean(replay)) } : undefined} labelInValue
      onSearch={(search) => { setKeyword(search.slice(0, 120)); setPage(0); }}
      options={rows.map((row) => ({ value: identity(row), label: label(row, Boolean(replay)) }))}
      onChange={({ value: key }) => {
        const selected = rows.find((row) => identity(row) === key);
        if (selected) onChange?.({
          id: selected.id, version: selected.version, name: selected.name, kind: selected.kind,
          target_label: selected.target_label, verified: selected.verified,
        });
      }} />
    {data.error && <Typography.Text type="danger">{data.error}</Typography.Text>}
    {current && current.version !== value?.version && <Typography.Text type="warning">目标版本已变化，请重新确认。</Typography.Text>}
    <Space>
      <Button size="small" disabled={page === 0 || data.pending} onClick={() => setPage(page - 1)}>上一页</Button>
      <span>第 {page + 1} 页</span>
      <Button size="small" disabled={(data.value?.total ?? 0) <= (page + 1) * PAGE_SIZE || data.pending}
        onClick={() => setPage(page + 1)}>下一页</Button>
    </Space>
  </Space>;
}

function StepFields({ index, api, templates, replay, asOf }: {
  index?: number; api: Api; templates: Template[]; replay?: boolean; asOf?: string;
}) {
  const form = Form.useFormInstance();
  const relative = (field: string) => index === undefined ? field : [index, field];
  const absolute = (field: string) => index === undefined ? field : ['steps', index, field];
  const target = Form.useWatch(absolute('target'), form) as Selection | undefined;
  const actions = templates.find((item) => item.kind === target?.kind)?.actions ?? [];
  return <div className="external-actions-fields">
    <Form.Item name={relative('target')} label="连接器" rules={required}
      getValueFromEvent={(value: Selection) => {
        form.setFieldValue(absolute('action'), undefined);
        return value;
      }}>
      <ConnectorChoice key={asOf ?? 'current'} api={api} replay={replay} asOf={asOf} />
    </Form.Item>
    <Form.Item name={relative('action')} label="动作" rules={required}>
      <Select disabled={!target} options={actions.map((value) => ({ value, label: titleOf(value) }))} />
    </Form.Item>
  </div>;
}

type Props = { api: Api; templates: Template[]; close: () => void };
export function RunEditor({ api, templates, close, orderNo, control, recovery, saved }: Props & {
  orderNo?: string; control?: Control; recovery?: Run; saved: (run: Run) => void;
}) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Submit>();
  const key = useRef(crypto.randomUUID());
  const [policy] = useState(control);
  const replay = !recovery && policy?.mode === 'replay';
  const cutoff = Form.useWatch('as_of', form) as string | undefined;
  const asOf = replay ? replayTime(cutoff) : undefined;
  const changed = Boolean(!recovery && policy && control?.version !== policy.version);
  const outstanding = recovery?.steps.filter((step) => step.status === 'pending' || step.status === 'failed') ?? [];
  return <GuardedDrawerForm<Submit> title={recovery ? '重新核算待派发步骤' : '提交外部动作'} form={form} onClosed={close}
    initialValues={{ order_no: recovery?.order_no ?? orderNo ?? '', steps: recovery ? outstanding.map(() => ({} as Choice)) : [{} as Choice] }}
    onFinish={async (values) => {
      setError(undefined);
      try {
        if (!recovery && (!policy || changed)) {
          setError('放权档位已变化，请关闭后重新确认提交');
          return false;
        }
        const confirmedTime = replay ? replayTime(values.as_of) : undefined;
        if (replay && !confirmedTime) {
          setError('请填写有效且不晚于当前的回放截止时间');
          return false;
        }
        const steps = await confirmedSteps(api, values.steps, confirmedTime);
        if (recovery) {
          saved(await post<Run>(api, `/runs/${recovery.id}/recover`, { version: recovery.version, steps }));
        } else {
          saved(await post<Run>(api, '/runs', {
            order_no: values.order_no, idempotency_key: key.current, steps, as_of: confirmedTime, control_version: policy?.version,
          }));
        }
        return true;
      } catch (reason) {
        setError(reason instanceof Error && !(reason instanceof RangeError) ? reason.message : errorMessage(reason));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} />}
    {changed && <Alert showIcon type="warning" message="放权档位已变化，请关闭窗口后重新确认。" />}
    {!recovery && policy && <Typography.Text type="secondary">提交档位 · {modes[policy.mode]}</Typography.Text>}
    <Form.Item name="order_no" label="销售订单号" rules={required}><Input maxLength={120} disabled={Boolean(recovery)} /></Form.Item>
    {policy?.mode === 'replay' && !recovery && <Form.Item name="as_of" label="回放截止时间" rules={required}>
      <Input type="datetime-local" />
    </Form.Item>}
    <Form.List name="steps">
      {(fields, { add, remove, move }) => <Space direction="vertical" className="external-actions-stack">
        {fields.map((field, index) => <Card key={field.key} size="small"
          title={recovery ? titleOf(outstanding[index].action) : `步骤 ${index + 1}`}>
          <StepFields index={field.name} api={api} templates={templates} replay={replay} asOf={asOf} />
          {!recovery && <Space>
            <Button disabled={index === 0} onClick={() => move(index, index - 1)}>上移</Button>
            <Button disabled={index === fields.length - 1} onClick={() => move(index, index + 1)}>下移</Button>
            <Button disabled={fields.length === 1} onClick={() => remove(field.name)}>移除</Button>
          </Space>}
        </Card>)}
        {!recovery && <Button disabled={fields.length >= 8} onClick={() => add()}>添加步骤</Button>}
      </Space>}
    </Form.List>
  </GuardedDrawerForm>;
}

export function GrantEditor({ api, templates, close, saved }: Props & { saved: () => void }) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Grant>();
  return <GuardedDrawerForm<Grant> title="新增额度授权" form={form} onClosed={close}
    onFinish={async (values) => {
      const expires = new Date(values.expires_at);
      if (!Number.isFinite(expires.getTime()) || expires.getTime() <= Date.now()) {
        setError('授权截止时间须晚于当前时间');
        return false;
      }
      setError(undefined);
      try {
        const [step] = await confirmedSteps(api, [values]);
        await post(api, '/grants', { ...step, max_amount: values.max_amount, expires_at: expires.toISOString(), object_type: 'sales_order' });
        saved();
        return true;
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : errorMessage(reason));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} />}
    <StepFields api={api} templates={templates} />
    <Form.Item name="max_amount" label="单笔金额上限（元）" rules={required}>
      <InputNumber stringMode min="0" precision={6} />
    </Form.Item>
    <Form.Item name="expires_at" label="授权截止时间" rules={required}><Input type="datetime-local" /></Form.Item>
  </GuardedDrawerForm>;
}
