import { Alert, Button, Form, Input, Select } from 'antd';
import { useState } from 'react';
import { historyFilterFields, historyQuery, normalizeHistoryFilters, type HistoryFilterValues } from './api';
import { statusLabel } from './catalog';

type Values = { q: string; status: string | null; actor: string; from: string; to: string };

function formValues(filters: HistoryFilterValues, audit: boolean): Values {
  return {
    q: filters.q ?? '',
    status: filters.status ?? (audit ? '' : null),
    actor: filters.actor ?? '',
    from: filters.from ?? '',
    to: filters.to ?? '',
  };
}

export function HistoryFilters({ search, filters, audit, actor, statuses, addressError, reset, apply }: {
  search: URLSearchParams; filters: ReturnType<typeof normalizeHistoryFilters>;
  audit: boolean; actor: string; statuses: string[]; addressError?: string;
  reset: () => void; apply: (changes: Record<string, string | undefined>) => void;
}) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Values>();
  const initial = formValues(filters.values, audit);
  // 无效日期用文本显示原条件，便于直接纠正，列表和导出仍被阻断。
  if (filters.errors.from) initial.from = search.get(historyQuery('from')) ?? '';
  if (filters.errors.to) initial.to = search.get(historyQuery('to')) ?? '';
  const addressProblems = [...Object.values(filters.errors), addressError].filter(Boolean);

  function submit(values: Values) {
    if (addressError) return;
    // 保留未编辑的 URL 原值，既不删除无效条件，也不改变截断末尾的有效空格。
    const submitted = Object.fromEntries(historyFilterFields.map((name) => [name,
      values[name] === initial[name] ? search.get(historyQuery(name)) : values[name] || null,
    ]));
    const canonical = normalizeHistoryFilters(submitted, audit, statuses);
    const problems = Object.values(canonical.errors);
    if (problems.length) {
      setError(problems.join('。'));
      return;
    }
    setError(undefined);
    form.setFieldsValue(formValues(canonical.values, audit));
    apply(Object.fromEntries(historyFilterFields.map((name) => [
      name, canonical.values[name] ? submitted[name] ?? undefined : undefined,
    ])));
  }

  function clear() {
    setError(undefined);
    form.setFieldsValue(formValues({}, audit));
    reset();
  }

  return <>
    {addressProblems.length > 0 && <Alert type="error" showIcon message="历史筛选条件无效"
      description={addressProblems.join('。') + '。请纠正筛选条件或重置。'} />}
    <Form<Values> form={form} className="history-filters" layout="vertical" initialValues={initial} onFinish={submit}>
      <Form.Item label="关键词" name="q">
        <Input allowClear maxLength={120} placeholder={audit ? '操作人姓名或动作代码' : '搜索记录'} />
      </Form.Item>
      <Form.Item label={audit ? '动作代码' : '状态'} name="status">
        {audit ? <Input allowClear maxLength={80} /> : <Select allowClear placeholder="全部"
          options={statuses.map((status) => ({ value: status, label: statusLabel(status) }))} />}
      </Form.Item>
      <Form.Item label={actor + '编号'} name="actor">
        <Input inputMode="numeric" />
      </Form.Item>
      <Form.Item label="开始日期" name="from">
        <Input type={filters.errors.from ? 'text' : 'date'} max="9999-12-31" />
      </Form.Item>
      <Form.Item label="结束日期" name="to">
        <Input type={filters.errors.to ? 'text' : 'date'} max="9999-12-31" />
      </Form.Item>
      <div className="history-filter-actions">
        <Button htmlType="submit" type="primary" disabled={Boolean(addressError)}>查询历史</Button>
        <Button onClick={clear}>重置筛选</Button>
      </div>
    </Form>
    {error && <Alert type="error" showIcon message={error} />}
  </>;
}
