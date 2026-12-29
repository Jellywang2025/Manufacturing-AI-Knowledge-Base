import { Alert, Button, Input, Select, Space, Spin } from 'antd';
import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { Field, Feedback } from '../../components/Controls';
import { FormDrawer } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { usePagedResource, useResource } from '../../lib/use-resource';
import { relationships, yuan, type ContractChoice } from './api';

export function useLedger<T>(api: Api, path: string, revision: number) {
  const [filters, setFilters] = useState({ q: '', status: '', date_from: '', date_to: '' });
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(20);
  const query = new URLSearchParams({ limit: String(size), offset: String((page - 1) * size) });
  for (const [key, value] of Object.entries(filters)) {
    if (value) query.set(key, value);
  }
  const result = usePagedResource<T>(api, `${path}?${query}`, revision);
  const filter = (key: keyof typeof filters, value: string) => {
    setFilters((prior) => ({ ...prior, [key]: value }));
    setPage(1);
  };
  return {
    result, filters, filter,
    remote: {
      total: result.value?.total ?? 0, page, size, keyword: filters.q,
      onPage: (current: number, perPage: number) => { setPage(current); setSize(perPage); },
      onKeyword: (value: string) => filter('q', value),
    },
  };
}

export function listTools(
  ledger: Pick<ReturnType<typeof useLedger>, 'filters' | 'filter'>,
  states: Readonly<Record<string, string>>,
): ReactNode[] {
  return [
    <Select key="status" aria-label="按状态筛选" value={ledger.filters.status} style={{ minWidth: 110 }}
      options={[{ value: '', label: '全部状态' }, ...Object.entries(states).map(([value, label]) => ({ label, value }))]}
      onChange={(value) => ledger.filter('status', value)} />,
    <Input key="from" type="date" aria-label="起始日期" value={ledger.filters.date_from}
      onChange={(event) => ledger.filter('date_from', event.target.value)} />,
    <Input key="to" type="date" aria-label="截止日期" value={ledger.filters.date_to}
      onChange={(event) => ledger.filter('date_to', event.target.value)} />,
  ];
}

export function TextField({ name, label, type = 'text', value, required = true, maxLength = 120, ...props }: {
  name: string; label: string; type?: 'text' | 'number' | 'date'; value?: string | number | null; required?: boolean;
  maxLength?: number; pattern?: string; min?: number; max?: number; step?: number;
}) {
  return <Field label={label}><Input name={name} type={type} defaultValue={value ?? undefined}
    required={required} maxLength={maxLength} {...props} /></Field>;
}

export function RelationshipField({ value = 'signing_customer' }: { value?: keyof typeof relationships }) {
  const [selected, select] = useState(value);
  return <>
    <Field label="付款关系"><Select value={selected} onChange={select}
      options={Object.entries(relationships).map(([value, label]) => ({ label, value }))}
      aria-label="付款关系" /></Field>
    <input type="hidden" name="relationship" value={selected} />
  </>;
}

export function value(form: FormData, name: string) { return String(form.get(name) ?? '').trim(); }

export function ContractPicker({ api, financial, label, selected, setSelected }: {
  api: Api; financial?: boolean; label: string; selected?: string; setSelected: (identifier: string) => void;
}) {
  const [query, search] = useState('');
  const [term, setTerm] = useState('');
  const [picked, setPicked] = useState<ContractChoice>();
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (financial && !open) return;
    const timer = window.setTimeout(() => setTerm(query.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [financial, open, query]);
  const path = financial ? '/otc/claim-contracts' : '/otc/delivery-contracts';
  const result = useResource<ContractChoice[]>(api, `${path}?q=${encodeURIComponent(term)}`);
  const rows = result.value ?? [];
  const choices = picked && !rows.some((row) => row.contract_id === picked.contract_id) ? [picked, ...rows] : rows;
  return <div data-otc-contract={label} data-otc-contract-id={selected}>
    <Field label={label}>
      <Select showSearch virtual={false} filterOption={false} loading={result.pending} onSearch={search} value={selected}
        aria-label={label} placeholder="输入合同编号" notFoundContent={result.pending ? <Spin size="small" /> : '无匹配合同'}
        onOpenChange={financial ? (visible) => {
          setOpen(visible);
          if (!visible) search('');
        } : undefined}
        onChange={(identifier) => {
          setPicked(choices.find((row) => row.contract_id === identifier));
          setSelected(identifier);
          if (!financial) search('');
        }}
        options={choices.map((row) => ({
          value: row.contract_id,
          label: `${row.contract_no} · ${row.customer_name ?? '客户待核'}${row.receivable_amount ? ' · ' + yuan(row.receivable_amount) : ''}`,
        }))} />
    </Field>
    <Feedback error={result.error} />
  </div>;
}

export function OperationDrawer({ title, submitText, onClose, onSubmit, children, done, marker }: {
  title: string; submitText: string; onClose: () => void;
  onSubmit: (form: FormData) => Promise<void>;
  children: ReactNode; done?: ReactNode; marker?: string;
}) {
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<{ message: string; status?: number }>();
  const [dirty, setDirty] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = new FormData(event.currentTarget);
    setFailure(undefined);
    setPending(true);
    try {
      await onSubmit(form);
      setDirty(false);
    } catch (error) {
      setFailure({
        message: error instanceof ApiError || error instanceof Error ? error.message : errorMessage(error),
        status: error instanceof ApiError ? error.status : undefined,
      });
    } finally {
      setPending(false);
    }
  }
  const inaccessible = failure?.status === 401 || failure?.status === 403 || failure?.status === 404;
  return <FormDrawer title={title} size="detail" onDismiss={pending ? undefined : onClose} dirty={dirty}>
    {failure && <Alert type="error" showIcon message={failure.message} role="alert"
      data-otc-result={marker && failure.status === 409 ? 'conflict' : undefined} />}
    {done ? <>{done}<Button onClick={onClose}>关闭</Button></> : !inaccessible && (
      <form onSubmit={(event) => void submit(event)} onChange={() => setDirty(true)}>
        <fieldset disabled={pending} className="otc-form-fields">
          {children}
        </fieldset>
        <Space>
          <Button type="primary" htmlType="submit" loading={pending}>{submitText}</Button>
          <Button data-drawer-dismiss>取消</Button>
        </Space>
      </form>
    )}
  </FormDrawer>;
}
