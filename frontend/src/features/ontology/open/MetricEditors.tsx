import { DrawerForm, ProFormList, ProFormSelect, ProFormText } from '@ant-design/pro-components';
import { useQuery } from '@tanstack/react-query';
import { Alert, Form, Space, Typography } from 'antd';
import { errorMessage, type Api } from '../../../lib/api';
import type { MetricSpec } from './metricTypes';
import type { ObjectGraph } from './types';

type Option = { id: number; name: string };
type Choices = { owners: Option[]; departments: Option[] };
type CreateCard = { metric_code: string; name: string; owner_user_id: number; departments: Record<string, number> };
const options = (rows: Option[]) => rows.map((row) => ({ value: row.id, label: row.name }));
const code = { required: true, pattern: /^[a-z][a-z0-9_]{0,63}$/, message: '请输入英文字母开头的小写编号' };

export function MetricCardEditor({ api, specs, onClose, onSave }: {
  api: Api; specs: MetricSpec[]; onClose: () => void; onSave: (form: object) => Promise<boolean>;
}) {
  const [form] = Form.useForm<CreateCard>();
  const metricCode = Form.useWatch('metric_code', form) as string | undefined;
  const metric = specs.find((row) => row.code === metricCode);
  const choices = useQuery({ queryKey: ['open-ontology', 'metric-options'],
    queryFn: ({ signal }) => api<Choices>('/ontology/metrics/options', { signal }),
  });
  return <DrawerForm<CreateCard> title="新建指标裁决卡" open width={560} form={form}
    onOpenChange={(open) => { if (!open) onClose(); }} drawerProps={{ destroyOnHidden: true }}
    onFinish={({ departments, ...values }) => onSave({ ...values, positions: metric?.candidates.map((candidate) => ({
      candidate: candidate.code, department_id: departments[candidate.code],
    })) })}>
    {choices.isError && <Alert type="error" message={errorMessage(choices.error)} />}
    <ProFormSelect name="metric_code" label="裁决指标" rules={[{ required: true }]} options={specs.map((spec) => ({
      value: spec.code, label: `${spec.label}（${spec.unit}）`,
    }))} />
    <ProFormText name="name" label="裁决卡名称" rules={[{ required: true, max: 120 }]} />
    <ProFormSelect name="owner_user_id" label="签字数据所有者" rules={[{ required: true }]} options={options(choices.data?.owners ?? [])} />
    {metric?.candidates.map((candidate) => <ProFormSelect key={candidate.code} name={['departments', candidate.code]}
      label={`${candidate.label} · 主张部门`} rules={[{ required: true }]} options={options(choices.data?.departments ?? [])} />)}
  </DrawerForm>;
}

type SpecInput = Omit<MetricSpec, 'version'>;

export function MetricSpecEditor({ api, draft, onClose, onSave }: {
  api: Api; draft?: MetricSpec; onClose: () => void; onSave: (form: object) => Promise<boolean>;
}) {
  const [form] = Form.useForm<SpecInput>();
  const graph = useQuery({ queryKey: ['open-ontology', 'graph'],
    queryFn: ({ signal }) => api<ObjectGraph>('/ontology/objects/graph', { signal }),
  });
  const objectCode = Form.useWatch('object_code', form) as string | undefined;
  const objects = graph.data?.objects.filter((object) => object.capabilities.includes('RulableMetric')) ?? [];
  const object = objects.find((item) => item.code === objectCode);
  const fields = object?.fields.map((field) => ({ value: field.code, label: `${field.name} · ${field.code}` })) ?? [];
  const initial = draft ?? { tax_basis: 'not_applicable', missing_value: 'unavailable', candidates: [] };
  return <DrawerForm<SpecInput> title={draft ? '修订指标声明' : '登记指标声明'} width={720} form={form} open
    onOpenChange={(open) => { if (!open) onClose(); }} drawerProps={{ destroyOnHidden: true }} initialValues={initial}
    onFinish={(values) => onSave({ ...values, version: (draft?.version ?? 0) + 1 })}>
    <Space align="start" wrap>
      <ProFormText name="code" label="指标编号" disabled={Boolean(draft)} rules={[code]} />
      <ProFormText name="label" label="指标名称" rules={[{ required: true }]} />
      <ProFormText name="unit" label="计量单位" rules={[{ required: true }]} />
    </Space>
    <ProFormSelect name="object_code" label="所属业务对象" disabled={Boolean(draft)} rules={[{ required: true }]}
      options={objects.map((item) => ({ value: item.code, label: item.name }))} />
    <ProFormSelect name="tax_basis" label="税口径" valueEnum={{ not_applicable: '不适用', tax_inclusive: '含税', tax_exclusive: '不含税' }} />
    <ProFormSelect name="dimensions" label="业务维度" mode="multiple" options={fields} />
    <ProFormSelect name="deduplicate_by" label="防重业务键" mode="multiple" options={fields} />
    <ProFormSelect name="evidence_fields" label="凭据字段" mode="multiple"
      options={object?.built_in ? [...fields, { value: 'raw_doc_no', label: '落仓原单编号' }] : fields} />
    <ProFormSelect name="missing_value" label="缺字段处理" valueEnum={{ unavailable: '标为数据不可用', reject: '拦截并核对' }} />
    <Typography.Paragraph type="secondary">口径支持求和 sum(数值,日期)、正向求和 sum_positive(数值,日期)、计数 count(编号,日期) 和比率 ratio(分子,分母,日期)。参数填写业务属性编号。</Typography.Paragraph>
    <ProFormList name="candidates" label="可选口径" creatorButtonProps={{ creatorButtonText: '添加候选口径' }}>
      <ProFormText name="code" label="口径编号" rules={[code]} />
      <ProFormText name="label" label="业务定义" rules={[{ required: true }]} />
      <ProFormText name="expression" label="聚合规则" rules={[{ required: true }]} />
    </ProFormList>
  </DrawerForm>;
}
