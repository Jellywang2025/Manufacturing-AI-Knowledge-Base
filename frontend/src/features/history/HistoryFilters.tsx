import { Alert, Button, Form, Input, InputNumber, Select } from 'antd';
import { useState } from 'react';
import { historyQuery } from './api';
import { statusLabel } from './catalog';

type Values = { q?: string; status?: string; actor?: number; from?: string; to?: string };
const fields = ['q', 'status', 'actor', 'from', 'to'] as const;

export function HistoryFilters({ search, audit, actor, statuses, apply }: {
  search: URLSearchParams; audit: boolean; actor: string; statuses: string[];
  apply: (changes: Record<string, string | undefined>) => void;
}) {
  const [error, setError] = useState(false);
  const [form] = Form.useForm<Values>();
  const initial: Values = {
    q: search.get(historyQuery('q')) ?? '',
    status: search.get(historyQuery('status')) ?? undefined,
    actor: Number(search.get(historyQuery('actor'))) || undefined,
    from: search.get(historyQuery('from')) ?? '',
    to: search.get(historyQuery('to')) ?? '',
  };
  function submit(values: Values) {
    if (values.from && values.to && values.from > values.to) {
      setError(true);
      return;
    }
    setError(false);
    apply(Object.fromEntries(fields.map((field) => [field, String(values[field] ?? '').trim() || undefined])));
  }
  return <>
    <Form<Values> form={form} className="history-filters" layout="vertical" initialValues={initial} onFinish={submit}>
      <Form.Item label="关键词" name="q">
        <Input allowClear maxLength={120} placeholder={audit ? '操作人姓名或动作代码' : '搜索记录'} />
      </Form.Item>
      <Form.Item label={audit ? '动作代码' : '状态'} name="status">
        {audit ? <Input allowClear maxLength={80} /> : <Select allowClear placeholder="全部"
          options={statuses.map((status) => ({ value: status, label: statusLabel(status) }))} />}
      </Form.Item>
      <Form.Item label={actor + '编号'} name="actor">
        <InputNumber min={1} max={2_147_483_647} precision={0} controls={false} />
      </Form.Item>
      <Form.Item label="开始日期" name="from"><Input type="date" max="9999-12-31" /></Form.Item>
      <Form.Item label="结束日期" name="to"><Input type="date" max="9999-12-31" /></Form.Item>
      <div className="history-filter-actions">
        <Button htmlType="submit" type="primary">查询历史</Button>
        <Button onClick={() => {
          setError(false);
          form.resetFields();
          apply(Object.fromEntries(fields.map((field) => [field, undefined])));
        }}>重置筛选</Button>
      </div>
    </Form>
    {error && <Alert type="error" showIcon message="开始日期不得晚于结束日期" />}
  </>;
}
