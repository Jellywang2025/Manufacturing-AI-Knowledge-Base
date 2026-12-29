import { Alert, Button, Card, Form, Input, InputNumber, Select, Space } from 'antd';
import { useState } from 'react';
import { GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../lib/api';
import {
  flagMetric, metricNames, operatorNames, phaseNames, riskMetrics, riskNames, saveAsset,
  type AssetDetail, type AssetFields, type Condition, type GuideStep, type Kind, type Metric, type Risk,
} from './api';

const required = [{ required: true, message: '请填写此项' }];
const nameRequired = [{ required: true, whitespace: true, message: '请填写此项' }];
const options = <Key extends string>(labels: Record<Key, string>) =>
  (Object.entries(labels) as [Key, string][]).map(([value, label]) => ({ value, label }));
const newClause = (risk: Risk): Condition =>
  ({ metric: riskMetrics[risk][0], operator: risk === 'commitment' ? 'eq' : 'gte', threshold: risk === 'commitment' ? true : '' });
const initialSteps: GuideStep[] = (Object.keys(phaseNames) as GuideStep['phase'][]).map((phase) => ({
  phase, title: '', instruction: '', skill_template: '',
}));

function ClauseFields({ group, clause, risk, removable, remove }: {
  group: number; clause: number; risk: Risk; removable: boolean; remove: () => void;
}) {
  const form = Form.useFormInstance<AssetFields>();
  const metricPath = ['content', 'groups', group, clause, 'metric'];
  const metric: Metric | undefined = Form.useWatch(metricPath, form);
  const isFlag = flagMetric(metric);
  return <Card size="small">
    <Form.Item name={[clause, 'metric']} label="指标" rules={required}>
      <Select options={riskMetrics[risk].map((value) => ({ value, label: metricNames[value] }))}
        onChange={(value: Metric) => {
          form.setFieldValue(['content', 'groups', group, clause, 'operator'], flagMetric(value) ? 'eq' : 'gte');
          form.setFieldValue(['content', 'groups', group, clause, 'threshold'], flagMetric(value) ? true : null);
        }} />
    </Form.Item>
    <Form.Item name={[clause, 'operator']} label="运算符" rules={required}>
      <Select options={options(operatorNames).filter(({ value }) => !isFlag || value === 'eq' || value === 'ne')} />
    </Form.Item>
    {isFlag ? <Form.Item name={[clause, 'threshold']} label="阈值" rules={required}
      normalize={(value: string) => value === 'true'}
      getValueProps={(value: boolean | null) => ({ value: typeof value === 'boolean' ? String(value) : undefined })}>
      <Select options={[{ value: 'true', label: '是' }, { value: 'false', label: '否' }]} />
    </Form.Item> : <Form.Item name={[clause, 'threshold']} label="阈值" rules={required}>
      <InputNumber stringMode style={{ width: '100%' }} />
    </Form.Item>}
    <Button htmlType="button" disabled={!removable} onClick={remove}>删除条件</Button>
  </Card>;
}

function RuleFields() {
  const risk = (Form.useWatch('object_type') as Risk | undefined) ?? 'receivable';
  return <>
    <Form.Item name={['content', 'action']} label="命中动作" rules={required}>
      <Select options={[{ value: 'trigger', label: '触发提案' }, { value: 'observe', label: '仅观察' }]} />
    </Form.Item>
    <Form.Item name={['content', 'level']} label="预警等级" rules={required}>
      <Select options={[{ value: 'high', label: '高危' }, { value: 'normal', label: '普通' }]} />
    </Form.Item>
    <p>组内条件全部满足，任一组命中即应用上述动作。</p>
    <Form.List name={['content', 'groups']}>
      {(groups, { add, remove }) => <Space direction="vertical" size="middle" className="rule-form-list">
        {groups.map((group, index) => <Card key={group.key} size="small" title={`条件组 ${index + 1}`}
          extra={<Button htmlType="button" disabled={groups.length <= 1} onClick={() => remove(group.name)}>移除本组</Button>}>
          <Form.List name={group.name}>
            {(clauses, fields) => <Space direction="vertical" className="rule-form-list">
              {clauses.map((clause) => <ClauseFields key={clause.key} group={group.name} clause={clause.name}
                risk={risk} removable={clauses.length > 1} remove={() => fields.remove(clause.name)} />)}
              <Button htmlType="button" disabled={clauses.length >= 12}
                onClick={() => fields.add(newClause(risk))}>添加条件</Button>
            </Space>}
          </Form.List>
        </Card>)}
        <Button htmlType="button" disabled={groups.length >= 8} onClick={() => add([newClause(risk)])}>添加条件组</Button>
      </Space>}
    </Form.List>
  </>;
}

function GuideFields() {
  return <Form.List name={['content', 'steps']}>
    {(steps, { add, remove, move }) => <Space direction="vertical" size="middle" className="rule-form-list">
      {steps.map((step, index) => <Card key={step.key} size="small" title={`步骤 ${index + 1}`}>
        <Form.Item name={[step.name, 'phase']} label="步骤阶段" rules={required}>
          <Select options={options(phaseNames)} />
        </Form.Item>
        <Form.Item name={[step.name, 'title']} label="步骤标题" rules={nameRequired}><Input maxLength={120} /></Form.Item>
        <Form.Item name={[step.name, 'instruction']} label="执行说明" rules={nameRequired}>
          <Input.TextArea rows={2} maxLength={2000} />
        </Form.Item>
        <Form.Item name={[step.name, 'skill_template']} label="可复用技能模板" rules={nameRequired}>
          <Input.TextArea rows={3} maxLength={2000} />
        </Form.Item>
        <Space wrap>
          <Button htmlType="button" disabled={!index} onClick={() => move(index, index - 1)}>上移</Button>
          <Button htmlType="button" disabled={index === steps.length - 1} onClick={() => move(index, index + 1)}>下移</Button>
          <Button htmlType="button" disabled={steps.length <= 3} onClick={() => remove(index)}>删除步骤</Button>
        </Space>
      </Card>)}
      <Button htmlType="button" disabled={steps.length >= 24}
        onClick={() => add({ phase: 'advise' })}>添加步骤</Button>
    </Space>}
  </Form.List>;
}

export function AssetEditor({ api, kind, existing, close, saved }: {
  api: Api; kind: Kind; existing?: AssetDetail; close: () => void; saved: (id: number) => void;
}) {
  const [form] = Form.useForm<AssetFields>();
  const [error, setError] = useState<string>();
  const [identifier, setIdentifier] = useState<number>();
  const label = kind === 'rule' ? '业务规则' : '场景指导书';
  return <GuardedDrawerForm<AssetFields> form={form} title={existing ? `编辑${label}` : `新建${label}`}
    submitter={{ searchConfig: { submitText: '保存草案', resetText: '取消' } }}
    initialValues={existing ?? {
      kind, object_type: 'receivable',
      content: kind === 'rule'
        ? { action: 'trigger', level: 'high', groups: [[newClause('receivable')]] }
        : { steps: initialSteps },
    }}
    onClosed={() => { if (identifier === undefined) close(); else saved(identifier); }}
    onFinish={async (values) => {
      setError(undefined);
      if (kind === 'guide' && 'steps' in values.content) {
        const order = Object.keys(phaseNames);
        const phases = values.content.steps.map(({ phase }) => order.indexOf(phase));
        if (new Set(phases).size !== 3 || phases.some((phase, index) => index > 0 && phase < phases[index - 1])) {
          setError('指导书须依次包含问数、问因、问策。');
          return false;
        }
      }
      try {
        const result = await saveAsset(api, { ...values, kind, object_type: existing?.object_type ?? values.object_type }, existing);
        setIdentifier(result.asset_id);
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        return false;
      }
    }}>
    {error && <Alert showIcon type="error" message={error} role="alert" />}
    <Form.Item name="title" label="名称" rules={nameRequired}><Input maxLength={120} /></Form.Item>
    <Form.Item name="summary" label="摘要" rules={nameRequired}><Input.TextArea rows={2} maxLength={500} /></Form.Item>
    <Form.Item name="object_type" label="目标对象" rules={required}>
      <Select options={options(riskNames)} disabled={Boolean(existing)} onChange={(risk: Risk) => {
        if (kind === 'rule') form.setFieldValue(['content', 'groups'], [[newClause(risk)]]);
      }} />
    </Form.Item>
    {kind === 'rule' ? <RuleFields /> : <GuideFields />}
  </GuardedDrawerForm>;
}
