import type { ProColumns } from '@ant-design/pro-components';
import { Alert, Button, Descriptions, Space, Table, Tag } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { Feedback, ResourceState } from '../../components/Controls';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { receiptsPath, relationships, yuan, type Claim, type Receipt } from './api';
import { ContractPicker, listTools, OperationDrawer, RelationshipField, TextField, useLedger, value } from './OtcControls';

const states = { unclaimed: '待认领', claimed: '已认领', disabled: '已停用' };
const amountPattern = '[0-9]{1,13}([.][0-9]{1,2})?';
type ReceiptAction = 'update' | 'disable' | 'claim';

function ReceiptForm({ api, close, saved }: { api: Api; close: () => void; saved: (id: number) => void }) {
  return <OperationDrawer title="登记银行流水" submitText="保存银行流水" onClose={close}
    onSubmit={async (form) => {
      const result = await api<{ id: number }>(receiptsPath, { method: 'POST', body: {
        bank_transaction_no: value(form, 'number'), received_on: value(form, 'date'),
        received_amount: value(form, 'amount'), payer_name: value(form, 'payer'),
        payer_relationship: value(form, 'relationship'), evidence_reference: value(form, 'evidence'),
      } });
      saved(result.id);
    }}>
    <TextField name="number" label="银行流水号" />
    <TextField name="date" label="到账日期" type="date" />
    <TextField name="amount" label="实到金额（元）" pattern={amountPattern} />
    <TextField name="payer" label="付款主体" />
    <RelationshipField value="affiliated_company" />
    <TextField name="evidence" label="银行回单依据" maxLength={500} />
  </OperationDrawer>;
}

function ReceiptMaintenance({ api, receipt, action, close, saved }: {
  api: Api; receipt: Receipt; action: Exclude<ReceiptAction, 'claim'>; close: () => void; saved: () => void;
}) {
  const disabling = action === 'disable';
  const path = `${receiptsPath}/${receipt.id}`;
  return <OperationDrawer title={disabling ? '停用银行流水' : '补充银行回单'}
    submitText={disabling ? '确认停用' : '保存回单依据'} onClose={close} onSubmit={async (form) => {
      if (disabling) await api(`${path}/disable`, { method: 'POST' });
      else await api(path, { method: 'PATCH', body: { evidence_reference: value(form, 'evidence') } });
      saved();
    }}>
    {disabling ? <p>停用流水 {receipt.bank_transaction_no}。银行流水号继续占用。</p>
      : <TextField name="evidence" label="补充回单依据" value={receipt.evidence_reference} maxLength={500} />}
  </OperationDrawer>;
}

function ClaimDrawer({ api, receipt, close }: {
  api: Api; receipt: Receipt; close: () => void;
}) {
  const [contracts, changeContracts] = useState<(string | undefined)[]>([undefined, undefined]);
  const [success, setSuccess] = useState<{ receipt: Receipt; claim: Claim }>();
  const [failedClaimId, setFailedClaimId] = useState<number>();
  const [retrying, setRetrying] = useState(false);
  const path = `${receiptsPath}/${receipt.id}`;

  async function readBack(identifier: number) {
    try {
      const result = await api<{ receipt: Receipt; claim: Claim }>(`${path}/claims/${identifier}`);
      if (result.receipt.id !== receipt.id || result.receipt.status !== 'claimed'
        || result.claim.receipt_id !== receipt.id || result.claim.id !== identifier) {
        throw new Error('认领回执暂不可用');
      }
      setSuccess(result);
    } catch {
      setFailedClaimId(identifier);
    }
  }

  const done = success ? <div className="otc-detail" data-otc-result="success" data-receipt-id={receipt.id}>
    <Alert type="success" showIcon role="status" message={success.receipt.unallocated_amount === '0.00' ? '核平成功' : '已认领，尚有未分摊余额'} />
    <ReceiptFacts receipt={success.receipt} />
    <ClaimFacts group={success.claim} />
  </div> : failedClaimId !== undefined ? <div className="otc-detail" data-otc-result="readback-error">
    <Alert type="error" showIcon message="认领已提交，回执读取失败" />
    <Button disabled={retrying} onClick={async () => {
      setRetrying(true);
      await readBack(failedClaimId);
      setRetrying(false);
    }}>重读认领回执</Button>
  </div> : undefined;
  return <OperationDrawer title="第三方代付拆单认领" submitText="提交拆单认领" onClose={close}
    done={done} marker="claim" onSubmit={async (form) => {
      if (contracts.some((contract) => !contract)) throw new Error('请选择每一条分摊对应的合同');
      const result = await api<{ id: number }>(`${path}/claims`, { method: 'POST', body: {
        evidence_reference: value(form, 'evidence'),
        allocations: contracts.map((contract, index) => ({
          contract_id: contract, amount: value(form, `amount-${index}`),
        })),
      } });
      await readBack(result.id);
    }}>
    <ReceiptFacts receipt={receipt} />
    <TextField name="evidence" label="代付委托依据" maxLength={500} />
    <h3>合同分摊</h3>
    {contracts.map((contract, index) => <div key={index} className="otc-allocation-fields">
      <ContractPicker api={api} financial label={`合同 ${index + 1}`} selected={contract}
        setSelected={(identifier) => changeContracts(contracts.map((prior, i) => i === index ? identifier : prior))} />
      <TextField name={`amount-${index}`} label={`分摊金额 ${index + 1}（元）`} pattern={amountPattern} />
    </div>)}
    <Space className="otc-row-actions">
      <Button disabled={contracts.length >= 100} onClick={() => changeContracts([...contracts, undefined])}>添加分摊</Button>
      {contracts.length > 1 && <Button onClick={() => changeContracts(contracts.slice(0, -1))}>移除末条</Button>}
    </Space>
  </OperationDrawer>;
}

function ReceiptFacts({ receipt }: { receipt: Receipt }) {
  return <Descriptions column={2} size="small" items={[
    { key: 'bank', label: '银行流水号', children: receipt.bank_transaction_no },
    { key: 'day', label: '到账日期', children: receipt.received_on },
    { key: 'payer', label: '付款主体', children: receipt.payer_name },
    { key: 'relationship', label: '付款关系', children: relationships[receipt.payer_relationship] },
    { key: 'received', label: '实到金额', children: yuan(receipt.received_amount) },
    { key: 'allocated', label: '已认领金额', children: yuan(receipt.claimed_amount) },
    { key: 'remaining', label: '未分摊金额', children: yuan(receipt.unallocated_amount) },
    { key: 'status', label: '状态', children: states[receipt.status] },
    { key: 'evidence', span: 2, label: '银行原始回单', children: receipt.original_evidence_reference },
    ...(receipt.evidence_reference !== receipt.original_evidence_reference ? [{
      key: 'latest', span: 2, label: '补充回单', children: receipt.evidence_reference,
    }] : []),
  ]} />;
}

function ClaimFacts({ group }: { group: Claim }) {
  return <>
    <Descriptions column={1} size="small" items={[{
      key: 'evidence', label: '代付委托依据', children: group.evidence_reference,
    }]} />
    <Table dataSource={group.allocations} rowKey="contract_id" size="small" pagination={false} columns={[
      { title: '认领合同', dataIndex: 'contract_no' },
      { title: '分摊金额', dataIndex: 'amount', align: 'right', render: (amount: string) => yuan(amount) },
      { title: '合同原单', dataIndex: 'source_record_no' },
    ]} />
  </>;
}

export function ReceiptLedger({ api, write }: { api: Api; write: boolean }) {
  const [{ revision, keepPreviousDetail }, setRefresh] = useState({ revision: 0, keepPreviousDetail: true });
  const [creating, create] = useState(false);
  const [selected, select] = useState<number>();
  const [action, setAction] = useState<ReceiptAction>();
  const refresh = (keepPreviousDetail = true) => setRefresh((current) => ({
    revision: current.revision + 1, keepPreviousDetail,
  }));
  const ledger = useLedger<Receipt>(api, receiptsPath, revision);
  const path = selected && !ledger.result.error ? `${receiptsPath}/${selected}` : null;
  const detail = useResource<Receipt>(api, path, revision, keepPreviousDetail, true);
  const receipt = detail.error ? undefined : detail.value;
  const groups = useResource<Claim[]>(api, receipt?.status === 'claimed' ? `${path}/claims` : null, revision);
  const columns: ProColumns<Receipt>[] = [
    { title: '银行流水号', key: 'bank_transaction_no', width: 220, render: (_, row) =>
      <Button type="link" className="otc-row-link" onClick={() => select(row.id)}>{row.bank_transaction_no}</Button> },
    { title: '付款主体', dataIndex: 'payer_name', width: 200 },
    { title: '到账日期', dataIndex: 'received_on', width: 140 },
    { title: '实到金额', dataIndex: 'received_amount', width: 150, align: 'right',
      render: (_, row) => yuan(row.received_amount) },
    { title: '状态', key: 'status', width: 120, render: (_, row) => <Tag color={
      row.status === 'unclaimed' ? 'gold' : row.status === 'claimed' ? 'green' : undefined
    }>{states[row.status]}</Tag> },
  ];
  return <>
    <Feedback error={ledger.result.error} />
    <BusinessTable id="otc-receipts" rowKey="id" columns={columns} rows={ledger.result.value?.items ?? []}
      remote={ledger.remote} onRefresh={refresh} loading={ledger.result.pending} empty="未找到银行流水"
      toolbar={[
        ...listTools(ledger, states),
        write && <Button key="new" type="primary" onClick={() => create(true)}>登记银行流水</Button>,
      ]} />
    {creating && write && <ReceiptForm api={api} close={() => create(false)} saved={(id) => {
      create(false); select(id); refresh();
    }} />}
    {selected && !action && <WorkbenchDrawer title={receipt?.bank_transaction_no ?? '银行流水详情'}
      onDismiss={() => select(undefined)}>
      <ResourceState state={detail}>
        {(item) => <div className="otc-detail">
          <ReceiptFacts receipt={item} />
          {write && item.status === 'unclaimed' && <Space wrap>
            <Button type="primary" onClick={() => setAction('claim')}>拆单认领</Button>
            <Button onClick={() => setAction('update')}>补充银行回单</Button>
            <Button danger onClick={() => setAction('disable')}>停用</Button>
          </Space>}
          {item.status === 'claimed' && <ResourceState state={groups}>
            {(entries) => entries.map((group) => <ClaimFacts group={group} key={group.id} />)}
          </ResourceState>}
        </div>}
      </ResourceState>
    </WorkbenchDrawer>}
    {write && receipt && action === 'claim' && <ClaimDrawer api={api} receipt={receipt}
      close={() => {
        // 重新读取流水状态后再开放详情操作。
        setAction(undefined);
        refresh(false);
      }} />}
    {write && receipt && action && action !== 'claim' && <ReceiptMaintenance api={api} receipt={receipt}
      action={action} close={() => setAction(undefined)} saved={() => { setAction(undefined); refresh(); }} />}
  </>;
}
