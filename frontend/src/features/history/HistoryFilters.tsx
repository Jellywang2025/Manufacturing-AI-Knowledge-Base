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

export function HistoryFilters({ search, filters, audit, actor, statuses, apply }: {
  search: URLSearchParams; filters: HistoryFilterValues; audit: boolean; actor: string; statuses: string[];
  apply: (changes: Record<string, string | undefined>) => void;
}) {
  const [error, setError] = useState<string>();
  const [form] = Form.useForm<Values>();
  const initial = formValues(filters, audit);

  function submit(values: Values) {
    // 保留未编辑的原始文本，确保长值截断后末尾的空格仍按既有查询语义处理。
    const submitted = {
      ...values,
      q: values.q === initial.q ? search.get(historyQuery('q')) : values.q,
      status: values.status === initial.status ? search.get(historyQuery('status')) : values.status,
    };
    const canonical = normalizeHistoryFilters(submitted, audit);
    if (values.actor && !canonical.actor) {
      setError('请输入 1 至 2147483647 的规范整数编号');
      return;
    }
    if ((values.from && !canonical.from) || (values.to && !canonical.to)) {
      setError('请输入有效日期');
      return;
    }
    if (canonical.from && canonical.to && canonical.from > canonical.to) {
      setError('开始日期不得晚于结束日期');
      return;
    }
    setError(undefined);
    form.setFieldsValue(formValues(canonical, audit));
    apply(Object.fromEntries(historyFilterFields.map((field) => [
      field, canonical[field] ? submitted[field] ?? undefined : undefined,
    ])));
  }

  function reset() {
    setError(undefined);
    form.setFieldsValue(formValues({}, audit));
    apply(Object.fromEntries(historyFilterFields.map((field) => [field, undefined])));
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
        <Input inputMode="numeric" />
      </Form.Item>
      {/* 浏览器日期控件不能显示 ISO 0000 年，保留深链原有的受限查询与可见值。 */}
      <Form.Item label="开始日期" name="from">
        <Input type={filters.from?.startsWith('0000-') ? 'text' : 'date'} max="9999-12-31" />
      </Form.Item>
      <Form.Item label="结束日期" name="to">
        <Input type={filters.to?.startsWith('0000-') ? 'text' : 'date'} max="9999-12-31" />
      </Form.Item>
      <div className="history-filter-actions">
        <Button htmlType="submit" type="primary">查询历史</Button>
        <Button onClick={reset}>重置筛选</Button>
      </div>
    </Form>
    {error && <Alert type="error" showIcon message={error} />}
  </>;
}
