import { ProForm, ProFormSelect, ProFormSwitch, ProFormText, ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, Form } from 'antd';
import { useState } from 'react';
import { FormDrawer, GuardedDrawerForm, useDiscardChanges } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { useWorkbenchLeaveGuard } from '../../lib/workbench-navigation';
import { basisNames, marginPath, orderPath, type Policy, type Row } from './api';

type Costs = {
  cost?: string; expedite: string; freight: string; discount: string; red_aligned: boolean; evidence: string; region?: string;
};
const amountPattern = /^(?:0|[1-9]\d{0,11})(?:\.\d{1,2})?$/u;
const amountRule = { pattern: amountPattern, message: '请输入最多两位小数的非负金额' };
const signedAmountRule = { pattern: /^-?(?:0|[1-9]\d{0,11})(?:\.\d{1,2})?$/u, message: '请输入十进制金额，最多两位小数' };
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
    <ProFormText name="region" label="归属区域" fieldProps={{ maxLength: 120 }} />
    <ProFormTextArea name="evidence" label="核对依据" rules={[{ required: true, whitespace: true }]}
      fieldProps={{ maxLength: 1000, showCount: true }} />
  </GuardedDrawerForm>;
}

export function PolicyEditor({ api, policy, close, saved }: {
  api: Api; policy: Policy; close: () => void; saved: () => void;
}) {
  const [error, setError] = useState<string>();
  const [stale, setStale] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState(false);
  const discard = useDiscardChanges();
  useWorkbenchLeaveGuard(dirty || pending, (proceed, stay) => {
    if (pending) stay?.();
    else discard(dirty, proceed, stay);
  });
  const [form] = Form.useForm<Omit<Policy, 'version'>>();
  const draft = useResource<Policy | null>(api, marginPath + '/policy/transfer-draft');
  return <FormDrawer title="确认企业毛利口径" onDismiss={pending ? undefined : close} dirty={dirty}>
    <ProForm<Omit<Policy, 'version'>> form={form} onValuesChange={() => setDirty(true)}
    submitter={{ submitButtonProps: { disabled: stale } }} initialValues={policy}
    onFinish={async (values) => {
      try {
        setPending(true);
        await api(marginPath + '/policy', { method: 'PUT', body: { ...values, version: policy.version } });
        saved();
        close();
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        if (failure instanceof ApiError && [401, 403, 404, 409].includes(failure.status)) setStale(true);
        return false;
      } finally {
        setPending(false);
      }
    }}>
    {error && <Alert type="error" showIcon message={error} />}
    {draft.value && <Button onClick={() => {
      if (draft.value) {
        form.setFieldsValue({
          basis: draft.value.basis, include_expedite: draft.value.include_expedite, redline: draft.value.redline,
        });
        setDirty(true);
      }
    }}>载入迁厂口径草案</Button>}
    <ProFormSelect name="basis" label="不含税收入" rules={[{ required: true }]}
      options={Object.entries(basisNames).map(([value, label]) => ({ value, label }))} />
    <ProFormSwitch name="include_expedite" label="分摊加急费" />
    <ProFormText name="redline" label="低毛利红线" extra="输入 0～1 的比例值，例如 0.1 表示 10%"
      rules={[{ required: true, pattern: /^(?:0(?:\.\d{1,6})?|1(?:\.0{1,6})?)$/u }]} />
    </ProForm>
  </FormDrawer>;
}

type MonthClose = Omit<Costs, 'cost'> & {
  period: string; contract?: string; invoice?: string; received?: string; cost?: string;
};

export function SnapshotEditor({ api, row, close, saved }: {
  api: Api; row: Row; close: () => void; saved: () => void;
}) {
  const [error, setError] = useState<string>();
  return <GuardedDrawerForm<MonthClose> title={'封存月度依据 · ' + row.order_no}
    onClosed={close} initialValues={{ expedite: '0', freight: '0', discount: '0', red_aligned: false }}
    onFinish={async (values) => {
      try {
        await api(orderPath(row.order_no) + '/snapshots', { method: 'POST', body: {
          ...values, contract: values.contract || null, invoice: values.invoice || null,
          received: values.received || null, cost: values.cost || null, fact_version: row.fact_version,
        } });
        saved();
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        return false;
      }
    }}>
    {error && <Alert type="error" showIcon message={error} />}
    <ProFormText name="period" label="归属月份首日" placeholder="YYYY-MM-01"
      rules={[{ required: true, pattern: /^\d{4}-(?:0[1-9]|1[0-2])-01$/u }]} />
    {([['contract', '签约收入'], ['invoice', '开票收入'], ['received', '实收收入'],
      ['cost', '生产成本'], ['expedite', '加急费'], ['freight', '运费'], ['discount', '折让']] as const)
      .map(([key, label]) => <ProFormText name={key} key={key} label={label + '（不含税元）'}
        rules={['expedite', 'freight', 'discount'].includes(key) ? [{ required: true }, amountRule]
          : [key === 'cost' ? amountRule : signedAmountRule]} />)}
    <ProFormText name="region" label="归属区域" fieldProps={{ maxLength: 120 }} />
    <ProFormSwitch name="red_aligned" label="该期红字已核平" />
    <ProFormTextArea name="evidence" label="经核对的历史台账依据"
      rules={[{ required: true, whitespace: true }]} fieldProps={{ maxLength: 1000 }} />
  </GuardedDrawerForm>;
}
