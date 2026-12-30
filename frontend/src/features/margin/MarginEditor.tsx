import { ProFormSelect, ProFormSwitch, ProFormText, ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, Form } from 'antd';
import { useState } from 'react';
import { GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { basisNames, marginPath, orderPath, type Policy, type Row } from './api';

type Costs = {
  cost?: string; expedite: string; freight: string; discount: string; red_aligned: boolean; evidence: string;
};
const amountPattern = /^(?:0|[1-9]\d{0,11})(?:\.\d{1,2})?$/u;
const amountRule = { pattern: amountPattern, message: '请输入最多两位小数的非负金额' };
export function CostEditor({ api, row, close, saved }: { api: Api; row: Row; close: () => void; saved: () => void }) {
  const [error, setError] = useState<string>();
  const [stale, setStale] = useState(false);
  return <GuardedDrawerForm<Costs> title={'补录成本 · ' + row.order_no} onClosed={close}
    submitter={{ submitButtonProps: { disabled: stale } }}
    initialValues={{ cost: row.cost ?? '', expedite: row.expedite, freight: row.freight, discount: row.discount,
      red_aligned: !row.reasons.some((reason) => reason.includes('红字')),
      evidence: row.evidence.find((point) => point.field === 'cost')?.reference ?? '' }}
    onFinish={async (values) => {
      try {
        await api(orderPath(row.order_no) + '/costs', { method: 'PUT', body: {
          ...values, cost: values.cost?.trim() || null, fact_version: row.fact_version,
        } });
        saved();
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        if (failure instanceof ApiError && [401, 403, 404, 409].includes(failure.status)) setStale(true);
        return false;
      }
    }}>
    {error && <Alert type="error" showIcon message={error} />}
    <ProFormText name="cost" label="不含税生产成本（元）" extra="依据尚缺时留空，已核实零成本请填 0" rules={[amountRule]} />
    {([['expedite', '加急费'], ['freight', '运费'], ['discount', '折让']] as const).map(([name, label]) =>
      <ProFormText key={name} name={name} label={label + '（元）'} rules={[{ required: true }, amountRule]} />)}
    <ProFormSwitch name="red_aligned" label="退货红字已核平" />
    <ProFormTextArea name="evidence" label="核对依据" rules={[{ required: true, whitespace: true }]}
      fieldProps={{ maxLength: 1000, showCount: true }} />
  </GuardedDrawerForm>;
}

export function PolicyEditor({ api, policy, close, saved }: {
  api: Api; policy: Policy; close: () => void; saved: () => void;
}) {
  const [error, setError] = useState<string>();
  const [stale, setStale] = useState(false);
  const [form] = Form.useForm<Omit<Policy, 'version'>>();
  const draft = useResource<Policy | null>(api, marginPath + '/policy/transfer-draft');
  return <GuardedDrawerForm<Omit<Policy, 'version'>> title="确认企业毛利口径" onClosed={close} form={form}
    submitter={{ submitButtonProps: { disabled: stale } }} initialValues={policy}
    onFinish={async (values) => {
      try {
        await api(marginPath + '/policy', { method: 'PUT', body: { ...values, version: policy.version } });
        saved();
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        if (failure instanceof ApiError && [401, 403, 404, 409].includes(failure.status)) setStale(true);
        return false;
      }
    }}>
    {error && <Alert type="error" showIcon message={error} />}
    {draft.value && <Button onClick={() => {
      if (draft.value) form.setFieldsValue({
        basis: draft.value.basis, include_expedite: draft.value.include_expedite, redline: draft.value.redline,
      });
    }}>载入迁厂口径草案</Button>}
    <ProFormSelect name="basis" label="不含税收入" rules={[{ required: true }]}
      options={Object.entries(basisNames).map(([value, label]) => ({ value, label }))} />
    <ProFormSwitch name="include_expedite" label="分摊加急费" />
    <ProFormText name="redline" label="低毛利红线" extra="输入 0～1 的比例值，例如 0.1 表示 10%"
      rules={[{ required: true, pattern: /^(?:0(?:\.\d{1,6})?|1(?:\.0{1,6})?)$/u }]} />
  </GuardedDrawerForm>;
}
