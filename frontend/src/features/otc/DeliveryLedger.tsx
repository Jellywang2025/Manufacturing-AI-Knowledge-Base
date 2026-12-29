import type { ProColumns } from '@ant-design/pro-components';
import { Button, Descriptions, Input, Space, Table, Tag } from 'antd';
import { useId, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../components/BusinessTable';
import { Feedback, Field, ResourceState } from '../../components/Controls';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { usePagedResource, useResource } from '../../lib/use-resource';
import { deliveriesPath, deliveryDates, relationships, type DeliveryDetail, type DeliveryRow, type OrderChoice, type Segment } from './api';
import { ContractPicker, listTools, OperationDrawer, RelationshipField, TextField, useLedger, value } from './OtcControls';

const states = { active: '履约中', disabled: '已停用' };
type Action = { kind: 'edit' | 'reschedule' | 'contact' | 'disable' } |
  { kind: 'progress'; segment: Segment } | { kind: 'closeContact'; id: number; effectiveFrom: string };

function Dates({ detail }: { detail?: DeliveryDetail }) {
  return <div className="otc-date-fields">
    {(detail ? deliveryDates.slice(0, 3) : deliveryDates).map(([name, label]) =>
      <TextField key={name} name={name} label={label} type="date" value={detail?.[name]}
        required={name === 'customer_promised_receipt_date'} />)}
  </div>;
}

function PriorityField({ priority }: { priority?: boolean | null }) {
  return <Field label="重点订单"><select name="priority" defaultValue={priority == null ? '' : String(priority)}>
    <option value="">待确认</option>
    <option value="true">是</option>
    <option value="false">否</option>
  </select></Field>;
}

function priorityValue(form: FormData) {
  const selected = value(form, 'priority');
  return selected ? selected === 'true' : null;
}

function OrderPicker({ api, contract, searchForm }: { api: Api; contract?: string; searchForm: string }) {
  const [q, search] = useState('');
  const [offset, setOffset] = useState(0);
  const [chosen, choose] = useState<OrderChoice>();
  const limit = 20;
  const query = new URLSearchParams({ q, offset: String(offset), limit: String(limit) });
  const options = usePagedResource<OrderChoice>(api, contract
    ? `/otc/delivery-contracts/${encodeURIComponent(contract)}/orders?${query}` : null);
  const rows = options.value?.items ?? [];
  const choices = chosen && !rows.some((order) => order.number === chosen.number) ? [chosen, ...rows] : rows;
  return <>
    {contract && <Field label="搜索关联订单"><Input.Search
      form={searchForm} placeholder="输入订单编号" enterButton="查找" maxLength={120}
      onSearch={(term) => { setOffset(0); search(term.trim()); }} />
    </Field>}
    <Field label="销售订单"><select className="otc-native-select" name="order" required
      disabled={!contract || Boolean(options.error)} value={chosen?.number ?? ''}
      onChange={(event) => choose(choices.find((order) => order.number === event.target.value))}>
      <option value="">{contract && options.pending ? '正在读取关联订单…' : '请选择关联订单'}</option>
      {choices.map((order) => <option key={order.number} value={order.number}>
        {order.number} · {order.planned_quantity ?? '数量待核'} 件
      </option>)}
    </select></Field>
    {options.value && (offset > 0 || options.value.total > limit) && <Space className="otc-row-actions">
      <Button disabled={offset === 0} onClick={() => setOffset(offset - limit)}>上一页订单</Button>
      <span>共 {options.value.total} 张订单</span>
      <Button disabled={offset + limit >= options.value.total} onClick={() => setOffset(offset + limit)}>下一页订单</Button>
    </Space>}
    <Feedback error={options.error} />
  </>;
}

function CommitmentForm({ api, close, saved }: { api: Api; close: () => void; saved: (id: number) => void }) {
  const [contract, selectContract] = useState<string>();
  const [count, setCount] = useState(1);
  const searchForm = useId();
  // 保留搜索框的原生输入法事件，将隐式提交留在查询表单。
  return <><form id={searchForm} onSubmit={(event) => event.preventDefault()} /><OperationDrawer
    title="登记交付承诺" submitText="保存承诺" onClose={close} onSubmit={async (form) => {
    if (!contract || !value(form, 'order')) throw new Error('请选择合同与关联的销售订单');
    const response = await api<{ id: number }>(deliveriesPath, { method: 'POST', body: {
      contract_id: contract, sales_order_no: value(form, 'order'),
      priority: priorityValue(form),
      ...Object.fromEntries(deliveryDates.map(([field]) => [field, value(form, field) || null])),
      payer: { name: value(form, 'payer'), relationship: value(form, 'relationship') },
      contact: {
        name: value(form, 'contact'), effective_from: value(form, 'effective_from'),
        effective_to: value(form, 'effective_to') || null,
      },
      segments: Array.from({ length: count }, (_, index) => ({
        segment_no: value(form, `segment-${index}`), planned_quantity: Number(value(form, `quantity-${index}`)),
      })),
    } });
    saved(response.id);
  }}>
    <ContractPicker api={api} label="签约合同" selected={contract} setSelected={selectContract} />
    <OrderPicker key={contract} api={api} contract={contract} searchForm={searchForm} />
    <Dates />
    <PriorityField />
    <TextField name="payer" label="付款主体" />
    <RelationshipField />
    <TextField name="contact" label="联系人或经办人" />
    <div className="otc-date-fields">
      <TextField name="effective_from" label="生效日" type="date" />
      <TextField name="effective_to" label="截止日" type="date" required={false} />
    </div>
    <h3>交付分段</h3>
    {Array.from({ length: count }, (_, index) => <div key={index} className="otc-date-fields">
      <TextField name={`segment-${index}`} label={`分段编号 ${index + 1}`} value={String(index + 1).padStart(2, '0')} />
      <TextField name={`quantity-${index}`} label={`计划量 ${index + 1}`} type="number" min={1} step={1} />
    </div>)}
    <Space className="otc-row-actions">
      <Button disabled={count >= 100} onClick={() => setCount(count + 1)}>添加一段</Button>
      {count > 1 && <Button onClick={() => setCount(count - 1)}>移除末段</Button>}
    </Space>
  </OperationDrawer></>;
}

function DeliveryAction({ api, detail, action, close, saved }: {
  api: Api; detail: DeliveryDetail; action: Action; close: () => void; saved: () => void;
}) {
  const resource = `${deliveriesPath}/${detail.id}`;
  const title = {
    edit: '编辑交付承诺', reschedule: '登记客户协商改期', contact: '登记接任经办人',
    progress: '更新发货与签收', closeContact: '登记经办人截止日', disable: '停用交付承诺',
  }[action.kind];
  return <OperationDrawer title={title} submitText={action.kind === 'disable' ? '确认停用' : '保存'}
    onClose={close} onSubmit={async (form) => {
      switch (action.kind) {
        case 'edit':
          await api(resource, { method: 'PATCH', body: {
            priority: priorityValue(form),
            ...Object.fromEntries(deliveryDates.slice(0, 3).map(([field]) => [field, value(form, field) || null])),
            payer: { name: value(form, 'payer'), relationship: value(form, 'relationship') },
          } });
          break;
        case 'reschedule':
          await api(`${resource}/reschedules`, { method: 'POST', body: {
            reason: 'customer_requested', new_customer_promised_receipt_date: value(form, 'new_date'),
            evidence_reference: value(form, 'evidence'),
          } });
          break;
        case 'contact':
          await api(`${resource}/contacts`, { method: 'POST', body: {
            name: value(form, 'name'), effective_from: value(form, 'from'), effective_to: value(form, 'to') || null,
          } });
          break;
        case 'closeContact':
          await api(`${resource}/contacts/${action.id}`, { method: 'PATCH', body: { effective_to: value(form, 'to') } });
          break;
        case 'progress':
          await api(`${resource}/segments/${encodeURIComponent(action.segment.segment_no)}`, { method: 'PUT', body: {
            shipped_quantity: Number(value(form, 'shipped')), signed_quantity: Number(value(form, 'signed')),
            signed_on: value(form, 'signed_on') || null, evidence_reference: value(form, 'evidence') || null,
          } });
          break;
        case 'disable':
          await api(`${resource}/disable`, { method: 'POST' });
          break;
      }
      saved();
    }}>
    {action.kind === 'edit' && <>
      <Dates detail={detail} />
      <PriorityField priority={detail.priority} />
      <TextField name="payer" label="付款主体" value={detail.payer.name} />
      <RelationshipField value={detail.payer.relationship} />
    </>}
    {action.kind === 'reschedule' && <>
      <p>原承诺日 <strong>{detail.customer_promised_receipt_date}</strong></p>
      <TextField name="new_date" label="新客户收货承诺日" type="date" />
      <TextField name="evidence" label="客户书面依据" maxLength={500} />
    </>}
    {action.kind === 'contact' && <>
      <TextField name="name" label="接任经办人" />
      <TextField name="from" label="生效日" type="date" />
      <TextField name="to" label="截止日" type="date" required={false} />
    </>}
    {action.kind === 'closeContact' && <>
      <p>原生效日 {action.effectiveFrom}</p>
      <TextField name="to" label="截止日" type="date" />
    </>}
    {action.kind === 'progress' && <>
      <p>分段 {action.segment.segment_no} · 计划 {action.segment.planned_quantity} 件</p>
      <TextField name="shipped" label="已发量" type="number" value={action.segment.shipped_quantity}
        min={0} max={action.segment.planned_quantity} step={1} />
      <TextField name="signed" label="已签收量" type="number" value={action.segment.signed_quantity}
        min={0} max={action.segment.planned_quantity} step={1} />
      <TextField name="signed_on" label="签收日期" type="date" value={action.segment.completed_on} required={false} />
      <TextField name="evidence" label="签收或发货依据" value={action.segment.evidence_reference}
        required={false} maxLength={500} />
    </>}
    {action.kind === 'disable' && <p>停用 {detail.sales_order_no} 的承诺。已登记的交付和改期历史可继续查看。</p>}
  </OperationDrawer>;
}

function DeliveryContent({ detail, write, open }: { detail: DeliveryDetail; write: boolean; open: (action: Action) => void }) {
  const editable = write && detail.status === 'active';
  return <div className="otc-detail">
    <Space>
      <Tag>{states[detail.status]}</Tag>
      {detail.reschedules.length > 0 && <Tag color="blue">客户协商改期</Tag>}
      {detail.is_breached && <Tag color="red">承诺逾期</Tag>}
    </Space>
    <Descriptions size="small" column={2} items={[
      { key: 'contract', label: '签约合同', children: detail.contract_no },
      { key: 'customer', label: '签约客户', children: detail.signing_customer_name },
      { key: 'payer', label: '付款主体', children: detail.payer.name },
      { key: 'priority', label: '重点订单', children: detail.priority == null ? '待确认' : detail.priority ? '是' : '否' },
      { key: 'relationship', label: '付款关系', children: relationships[detail.payer.relationship] },
      ...deliveryDates.map(([name, label]) => ({ key: name, label, children: detail[name] ?? '待登记' })),
      { key: 'contractSource', label: '合同原单', children: `${detail.source.raw_doc_no} · 批次 ${detail.source.batch_id}` },
      { key: 'orderSource', label: '订单原单', children: `${detail.order_source.raw_doc_no} · 批次 ${detail.order_source.batch_id}` },
    ]} />
    {editable && <Space wrap>
      <Button onClick={() => open({ kind: 'edit' })}>编辑承诺</Button>
      <Button onClick={() => open({ kind: 'reschedule' })}>登记协商改期</Button>
      <Button onClick={() => open({ kind: 'contact' })}>登记经办人</Button>
      <Button danger onClick={() => open({ kind: 'disable' })}>停用</Button>
    </Space>}
    <h3>分段进度</h3>
    <Table size="small" rowKey="segment_no" pagination={false} dataSource={detail.segments} columns={[
      { title: '分段', dataIndex: 'segment_no' }, { title: '计划', dataIndex: 'planned_quantity' },
      { title: '已发', dataIndex: 'shipped_quantity' }, { title: '待发', dataIndex: 'pending_quantity' },
      { title: '已签收', dataIndex: 'signed_quantity' },
      ...(editable ? [{ title: '操作', render: (_: unknown, segment: Segment) =>
        <Button size="small" onClick={() => open({ kind: 'progress', segment })}>录入进度</Button> }] : []),
    ]} />
    <h3>客户协商改期记录</h3>
    <Table size="small" rowKey="id" dataSource={detail.reschedules} locale={{ emptyText: '暂无改期记录' }}
      pagination={{ pageSize: 5 }} columns={[
        { title: '原承诺日', dataIndex: 'old_customer_promised_receipt_date' },
        { title: '新承诺日', dataIndex: 'new_customer_promised_receipt_date' },
        { title: '书面依据', dataIndex: 'evidence_reference' },
      ]} />
    <h3>历史经办人</h3>
    <Table size="small" rowKey="id" dataSource={detail.contacts} pagination={{ pageSize: 5 }} columns={[
      { title: '经办人', dataIndex: 'name' }, { title: '生效日', dataIndex: 'effective_from' },
      { title: '截止日', render: (_, contact) => contact.effective_to ?? (editable
        ? <Button size="small" onClick={() => open({
          kind: 'closeContact', id: contact.id, effectiveFrom: contact.effective_from,
        })}>登记截止日</Button> : '未截止') },
    ]} />
  </div>;
}

export function DeliveryLedger({ api, write }: { api: Api; write: boolean }) {
  const [search, setSearch] = useSearchParams();
  const [revision, setRevision] = useState(0);
  const [creating, create] = useState(false);
  const [local, setLocal] = useState<number>();
  const linked = search.get('commitment');
  const selected = local ?? (linked && /^[1-9][0-9]{0,9}$/.test(linked)
    && Number(linked) <= 2_147_483_647 ? Number(linked) : undefined);
  function select(id?: number) {
    setLocal(id);
    if (!id && linked) {
      const updated = new URLSearchParams(search);
      updated.delete('commitment');
      setSearch(updated, { replace: true });
    }
  }
  const [action, openAction] = useState<Action>();
  const refresh = () => setRevision((current) => current + 1);
  const ledger = useLedger<DeliveryRow>(api, deliveriesPath, revision);
  const detail = useResource<DeliveryDetail>(api, selected && !ledger.result.error
    ? `${deliveriesPath}/${selected}` : null, revision, false, true);
  const columns: ProColumns<DeliveryRow>[] = [{
    title: '合同与订单', key: 'order', width: 270,
    render: (_, row) => <div>
      <Button type="link" className="otc-row-link" onClick={() => select(row.id)}>{row.sales_order_no}</Button>
      <div>{row.contract_no} · {row.signing_customer_name}</div>
      {row.negotiated && <Tag color="blue">协商改期</Tag>}
      {row.status === 'disabled' && <Tag>已停用</Tag>}
    </div>,
  }, ...deliveryDates.map(([name, title]): ProColumns<DeliveryRow> => ({
    key: name, title, width: 150, render: (_, row) => <span className="otc-date">{row[name] ?? '待登记'}</span>,
  }))];
  return <>
    <Feedback error={ledger.result.error} />
    <BusinessTable id="otc-deliveries" rowKey="id" rows={ledger.result.value?.items ?? []} columns={columns}
      remote={ledger.remote} onRefresh={refresh} loading={ledger.result.pending} empty="未找到交付承诺"
      toolbar={[
        ...listTools(ledger, states),
        write && <Button key="new" type="primary" onClick={() => create(true)}>登记交付承诺</Button>,
      ]} />
    {creating && write && <CommitmentForm api={api} close={() => create(false)} saved={(id) => {
      create(false); select(id); refresh();
    }} />}
    {selected && !action && <WorkbenchDrawer title={detail.value?.sales_order_no ?? '交付承诺详情'}
      onDismiss={() => select(undefined)}>
      <ResourceState state={{ ...detail, error: ledger.result.error ?? detail.error }}>
        {(item) => <DeliveryContent detail={item} write={write} open={openAction} />}
      </ResourceState>
    </WorkbenchDrawer>}
    {write && action && detail.value && <DeliveryAction api={api} detail={detail.value} action={action}
      close={() => openAction(undefined)} saved={() => { openAction(undefined); refresh(); }} />}
  </>;
}
