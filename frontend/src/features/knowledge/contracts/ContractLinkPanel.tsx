import { useEffect, useId, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, ResourceState } from '../../../components/ui';
import { paths } from '../../../layout/navigation';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { contractLinkPath, contractQuery, type ContractLink, type ContractRecord } from './api';
import { ContractIdentity, ContractSearch } from './ContractSearch';
import './contracts.css';

export function ContractLinkPanel({ api, documentId, canManage }: {
  api: Api; documentId: number; canManage: boolean;
}) {
  const [selected, setSelected] = useState<ContractRecord>();
  const [contractNo, setContractNo] = useState('');
  const mutation = useMutation();
  const path = contractLinkPath(documentId);
  const resource = useResource<ContractLink>(api, path, mutation.revision);
  const request = useRef<AbortController>(null);
  const radioName = useId();
  useEffect(() => () => request.current?.abort(), []);

  function confirm(record: ContractRecord) {
    const controller = new AbortController();
    request.current = controller;
    void mutation.run(async () => {
      try {
        await api(path, { method: 'PUT', body: { record_id: record.id }, signal: controller.signal });
      } catch (error) {
        if (error instanceof ApiError && [403, 404].includes(error.status)) setSelected(undefined);
        throw error;
      }
      if (!controller.signal.aborted) setContractNo(record.contract_no);
    }, '合同关联已保存');
  }

  return <section className="contract-link" aria-label="合同关联">
    <ResourceState state={resource}>{(link) => {
      const number = link.contract_no || contractNo;
      return link.status === 'LINKED' ? <>
        <p>已关联合同台账</p>
        <Link className="text-button" to={number ? `${paths.contracts}?${contractQuery(number)}` : paths.contracts}>
          打开合同台账
        </Link>
      </> : <>
        <p className="library-warning">待人工核对</p>
        {canManage && <ContractSearch api={api} disabled={mutation.pending}
          onSearch={() => setSelected(undefined)}>{(records) => <>
          <fieldset className="contract-candidates" disabled={mutation.pending}>
            <legend>选择与原件一致的合同记录</legend>
            {records.map((record) => {
              const indistinguishable = records.some((other) => other.id !== record.id
                && (other.customer_name || '') === (record.customer_name || '')
                && String(other.source_batch_id) === String(record.source_batch_id)
                && (other.source_record_no || '') === (record.source_record_no || '')
                && (other.source_row_no ?? null) === (record.source_row_no ?? null));
              return <label className="contract-candidate" key={record.id}>
                <input type="radio" name={radioName} checked={selected?.id === record.id}
                  disabled={indistinguishable} onChange={() => setSelected(record)} />
                <span className="contract-candidate-detail">
                  <ContractIdentity record={record} />
                  {indistinguishable && <small className="library-warning">与其他记录的来源信息相同，请核对原始台账。</small>}
                </span>
              </label>;
            })}
          </fieldset>
          <Button disabled={!selected || mutation.pending}
            onClick={() => { if (selected) confirm(selected); }}>
            {mutation.pending ? '正在关联…' : '确认关联'}
          </Button>
        </>}</ContractSearch>}
      </>;
    }}</ResourceState>
    <Feedback {...mutation.result} />
  </section>;
}
