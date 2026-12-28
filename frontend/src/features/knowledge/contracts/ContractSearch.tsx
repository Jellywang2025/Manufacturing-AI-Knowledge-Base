import { useState, type ReactNode } from 'react';
import { Button, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { contractRecordsPath, type ContractRecord } from './api';

export function ContractSearch({ api, initialNumber = '', disabled, onSearch, onQuery,
  emptyMessage = '未找到可查看的已生效合同记录。', children }: {
  api: Api; initialNumber?: string; disabled?: boolean; onSearch: () => void;
  onQuery?: (number: string) => void; emptyMessage?: string;
  children: (rows: ContractRecord[]) => ReactNode;
}) {
  const [number, setNumber] = useState(initialNumber);
  const [submitted, setSubmitted] = useState(initialNumber);
  const [attempt, setAttempt] = useState(0);
  const records = useResource<ContractRecord[]>(api, submitted ? contractRecordsPath(submitted) : null, attempt);
  return <div className="contract-search">
    <form className="contract-search-fields" onSubmit={(event) => {
      event.preventDefault();
      const query = number.trim();
      if (!query || disabled) return;
      onSearch();
      if (onQuery) onQuery(query);
      else {
        setSubmitted(query);
        setAttempt((value) => value + 1);
      }
    }}>
      <Field label="合同号"><input type="search" value={number} disabled={disabled} required
        onChange={(event) => {
          setNumber(event.target.value);
          if (event.target.value.trim() !== submitted) {
            setSubmitted('');
            onSearch();
          }
        }} /></Field>
      <Button type="submit" variant="primary" disabled={disabled || !number.trim()}>查询合同</Button>
    </form>
    {submitted && <ResourceState state={records}>{(rows) => rows.length ? children(rows)
      : <p className="muted">{emptyMessage}</p>}</ResourceState>}
  </div>;
}

function displayedText(value?: string | number | null) {
  return String(value ?? '').trim().replace(/\s+/g, ' ');
}

export function contractIdentity(record: ContractRecord) {
  const date = displayedText(record.signed_date);
  const amount = displayedText(record.contract_amount);
  const source = displayedText(record.source_record_no);
  const row = record.source_row_no;
  return [
    displayedText(record.contract_no),
    displayedText(record.customer_name) || '客户名称不明',
    date && `签订日期 ${date}`,
    amount && `合同金额 ${amount}`,
    [`来源批次 ${displayedText(record.source_batch_id)}`, source && `原始单号 ${source}`,
      typeof row === 'number' ? `第 ${row} 行` : ''].filter(Boolean).join(' · '),
  ] as const;
}

export function ContractIdentity({ record }: { record: ContractRecord }) {
  const [number, customer, signedDate, amount, provenance] = contractIdentity(record);
  return <span className="contract-identity">
    <span className="tabular">{number}</span>
    <span>{customer}</span>
    {signedDate && <span className="tabular">{signedDate}</span>}
    {amount && <span className="tabular">{amount}</span>}
    <small className="muted tabular">{provenance}</small>
  </span>;
}
