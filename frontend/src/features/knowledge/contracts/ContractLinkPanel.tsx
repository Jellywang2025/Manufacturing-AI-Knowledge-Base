import { useEffect, useId, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, ResourceState } from '../../../components/Controls';
import { paths } from '../../../layout/navigation';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { isDocumentAccessDenied, useDocumentAccessLoss } from '../library/access-loss';
import { contractLinkPath, contractQuery, type ContractLink, type ContractRecord, type RecordId } from './api';
import { contractIdentity, ContractIdentity, ContractSearch } from './ContractSearch';
import './contracts.css';

export function ContractLinkPanel({ api, documentId, canManage, onAccessLost }: {
  api: Api; documentId: number; canManage: boolean;
  onAccessLost?: (message: string) => void;
}) {
  const [selected, setSelected] = useState<RecordId>();
  const [confirmed, setConfirmed] = useState<Pick<ContractRecord, 'id' | 'contract_no'>>();
  const mutation = useMutation();
  const path = contractLinkPath(documentId);
  const resource = useResource<ContractLink>(api, path, mutation.revision);
  useDocumentAccessLoss(resource, onAccessLost);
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
        if (!controller.signal.aborted && error instanceof ApiError && isDocumentAccessDenied(error.status)) {
          setSelected(undefined);
          onAccessLost?.(error.message);
        }
        throw error;
      }
      if (!controller.signal.aborted) setConfirmed({ id: record.id, contract_no: record.contract_no });
    }, '合同关联已保存');
  }

  return <section className="contract-link" aria-label="合同关联">
    <ResourceState state={resource}>{(link) => {
      const legacyNumber = link.contract_no === undefined && confirmed && confirmed.id === link.record_id
        ? confirmed.contract_no : '';
      const number = link.contract_no?.trim() || legacyNumber;
      return link.status === 'LINKED' ? <>
        <p>已关联合同台账</p>
        <Link className="text-button" to={number && link.record_id !== null
          ? `${paths.contracts}?${contractQuery(number, link.record_id)}` : paths.contracts}>
          打开合同台账
        </Link>
      </> : <>
        <p className="library-warning">待人工核对</p>
        {canManage && <ContractSearch api={api} disabled={mutation.pending}
          onSearch={() => setSelected(undefined)}>{(records) => {
          const signatures = records.map((record) => JSON.stringify(contractIdentity(record)));
          const ambiguous = signatures.map((signature) => signatures.indexOf(signature) !== signatures.lastIndexOf(signature));
          const selection = records.find((record, index) => record.id === selected && !ambiguous[index]);
          return <>
            <fieldset className="contract-candidates" disabled={mutation.pending}>
              <legend>选择与原件一致的合同记录</legend>
              {records.map((record, index) => <label className="contract-candidate" key={record.id}>
                <input type="radio" name={radioName} checked={selection?.id === record.id}
                  disabled={ambiguous[index]} onChange={() => setSelected(record.id)} />
                <span className="contract-candidate-detail">
                  <ContractIdentity record={record} />
                  {ambiguous[index] && <small className="library-warning">与其他候选的合同信息相同，请核对原始台账。</small>}
                </span>
              </label>)}
            </fieldset>
            <Button disabled={!selection || mutation.pending}
              onClick={() => { if (selection) confirm(selection); }}>
              {mutation.pending ? '正在关联…' : '确认关联'}
            </Button>
          </>;
        }}</ContractSearch>}
      </>;
    }}</ResourceState>
    <Feedback {...mutation.result} />
  </section>;
}
