import { useState, type ReactNode } from 'react';
import { Button, Field, ResourceState } from '../../../components/ui';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { contractRecordsPath, type ContractRecord } from './api';

export function ContractSearch({ api, initialNumber = '', revision = 0, disabled, onSearch, children }: {
  api: Api; initialNumber?: string; revision?: number; disabled?: boolean; onSearch: () => void;
  children: (rows: ContractRecord[]) => ReactNode;
}) {
  const [number, setNumber] = useState(initialNumber);
  const [submitted, setSubmitted] = useState(initialNumber);
  const [attempt, setAttempt] = useState(0);
  const records = useResource<ContractRecord[]>(api, submitted ? contractRecordsPath(submitted) : null, revision + attempt);
  return <div className="contract-search">
    <form className="contract-search-fields" onSubmit={(event) => {
      event.preventDefault();
      if (!number.trim() || disabled) return;
      onSearch();
      setSubmitted(number.trim());
      setAttempt((value) => value + 1);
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
      : <p className="muted">未找到可查看的已生效合同记录。</p>}</ResourceState>}
  </div>;
}

export function ContractIdentity({ record }: { record: ContractRecord }) {
  const row = record.source_row_no;
  return <span className="contract-identity">
    <span className="tabular">{record.contract_no}</span>
    <span>{record.customer_name || '客户名称不明'}</span>
    <small className="muted tabular">来源批次 {record.source_batch_id}
      {record.source_record_no && ` · 原始单号 ${record.source_record_no}`}
      {typeof row === 'number' && ` · 第 ${row} 行`}
    </small>
  </span>;
}
