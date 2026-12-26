import { Typography } from 'antd';
import { BusinessTable } from '../../../components/BusinessTable';
import { CalendarClock, ChevronRight, Package, Wallet } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { type Api, errorMessage } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import {
  type Amount, type AnalyticsApi, type Order, type Overview, type Priority, type Receivable,
  type SupplementAttachment, type SupplementInput, type SupplementRevision, type WorkOrder,
  createAnalyticsApi, overviewPath, supplementPath,
} from '../api';
import './overview.css';

const stateTone: Record<string, string> = {
  已确认延期: 'danger', 临期未发齐: 'orange', 发收有差异: 'yellow', 缺签收凭据: 'blue',
  已确认逾期: 'danger', 即将到期: 'orange', '资料不足·待补依据': 'yellow', 已结清: 'green',
};
const missingLabel = {
  payment_term: '缺付款节点或有效账期', amount_conflict: '金额冲突，待核对',
  trigger_date: '缺已发生的付款触发日期', receivable_amount: '缺确认应收金额',
  payment_amount: '缺可核对的回款金额', contract_signed_date: '合同签订日期待核对',
};
const number = (value: Amount | null | undefined) => String(value ?? '—');
const amount = (value: Amount | null | undefined) => value === null || value === undefined ? '—' : `${number(value)} 元`;
const quantity = (value: Amount | null | undefined) => value === null || value === undefined ? '—' : `${number(value)} 件`;
const sourceDateFormat = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' });
const listDateFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC',
});
const supplementDate = (iso: string) => sourceDateFormat.format(new Date(iso));
const tableDate = (iso: string | null) => iso ? listDateFormat.format(new Date(iso)) : '—';

function StateLabel({ status }: { status: string }) {
  return <span className={`overview-state overview-state-${stateTone[status] ?? 'blue'}`}>{status}</span>;
}

type Selection = { type: 'order' | 'receivable' | 'work'; key: string };
type Props = {
  api: Api; token: string; workspaceId: number | null; signal?: AbortSignal; logout: () => void;
  canRead: boolean; canConfigure: boolean;
};

export function OverviewPage({ api, token, workspaceId, logout, canRead, canConfigure, signal }: Props) {
  const mutation = useMutation();
  const state = useResource<Overview>(api, canRead && workspaceId !== null ? overviewPath : null, mutation.revision, true);
  const transfer = useMemo(() => createAnalyticsApi(api, token, workspaceId, logout, signal), [api, token, workspaceId, logout, signal]);
  const [selection, select] = useState<Selection>();
  const [settings, setSettings] = useState(false);
  const [pendingPriority, setPriority] = useState<Priority>();
  const detailRef = useRef<HTMLDivElement>(null);
  const data = state.value;
  const priority = pendingPriority ?? data?.priority;

  async function changePriority(next: Priority) {
    await mutation.run(async () => {
      await api(`${overviewPath}/preference`, { method: 'PUT', body: { priority: next } });
      setPriority(next);
    }, '');
  }

  async function saveWarning(days: number) {
    await mutation.run(async () => {
      await api(`${overviewPath}/settings`, { method: 'PUT', body: { warning_days: days } });
      setSettings(false);
    }, '预警天数已更新');
  }

  const order = selection?.type === 'order' ? data?.orders.find((row) => row.sales_order_no === selection.key) : null;
  const work = selection?.type === 'work' ? data?.work_orders.find((row) => row.work_order_no === selection.key) : null;
  const receivable = selection?.type === 'receivable' && data
    ? [...data.receivables, ...(data.monitored_receivables ?? [])].find((row) => row.id === selection.key)
    : null;
  const showDetail = Boolean(order || work || receivable);
  useEffect(() => {
    if (showDetail && selection) {
      const narrow = window.matchMedia?.('(width < 1180px)').matches ?? false;
      detailRef.current?.focus({ preventScroll: !narrow });
    }
  }, [selection, showDetail]);

  return <div className="page-stack overview">
    <div className="page-heading overview-heading">
      <h1>经营预警概览</h1>
      <div className="overview-window">
        {data && <span><CalendarClock size={15} aria-hidden="true" /> 提前 {data.warning_days} 天预警</span>}
        {canRead && canConfigure && workspaceId !== null && <Button onClick={() => setSettings(true)}>预警设置</Button>}
      </div>
    </div>
    {!workspaceId ? <section className="panel empty-panel">请选择企业工作空间。</section>
      : !canRead ? <section className="panel empty-panel">当前账号暂无经营预警查看权限。</section>
        : <ResourceState state={state}>{(value) => {
          const orderList = <OrderList key="order" data={value} onSelect={select} selected={selection} />;
          const receivableList = <ReceivableList key="receivable" data={value} onSelect={select} selected={selection} />;
          return <>
            <div className="overview-toolbar" role="group" aria-label="首页置顶视角">
              <Button aria-pressed={priority === 'order_first'} disabled={mutation.pending} onClick={() => void changePriority('order_first')}>订单跟进优先</Button>
              <Button aria-pressed={priority === 'receivables_first'} disabled={mutation.pending} onClick={() => void changePriority('receivables_first')}>回款催收优先</Button>
            </div>
            {!settings && <Feedback {...mutation.result} />}
            <div className="overview-columns">
              <div className="overview-lists">
                {priority === 'receivables_first' ? [receivableList, orderList] : [orderList, receivableList]}
              </div>
              {showDetail && <WorkbenchDrawer title="经营单据明细" inline onDismiss={() => select(undefined)} hideClose>
                <div ref={detailRef} tabIndex={-1}>
                <div className="panel-heading overview-detail-heading">
                  <h2>{order ? `订单 ${order.sales_order_no}` : work ? `工单 ${work.work_order_no}` : `合同 ${receivable?.contract_no}`}</h2>
                  <Button onClick={() => select(undefined)}>关闭</Button>
                </div>
                <div className="panel-body">
                  {order && <OrderDetail item={order} />}
                  {work && <WorkDetail item={work} />}
                  {receivable && <ReceivableDetail key={receivable.id} item={receivable} api={api} transfer={transfer}
                    refresh={async () => { await mutation.run(async () => {}, '结算依据已保存'); }} />}
                </div>
                </div>
              </WorkbenchDrawer>}
            </div>
            {settings && <WarningSettings initial={value.warning_days} pending={mutation.pending}
              error={mutation.result.error} save={saveWarning} close={() => setSettings(false)} />}
          </>;
        }}</ResourceState>}
  </div>;
}

function ItemButton({ children, selected, onClick }: { children: ReactNode; selected: boolean; onClick: () => void }) {
  return <button className="overview-item-link" aria-expanded={selected} type="button" onClick={onClick}>
    <span>{children}</span><ChevronRight size={14} aria-hidden="true" />
  </button>;
}

type ListProps = { data: Overview; onSelect: (item: Selection) => void; selected?: Selection };

function OrderList({ data, onSelect, selected }: ListProps) {
  const orders = data.orders.filter((item) =>
    item.labels.length > 0 || item.review_sources?.length || item.review_shipment_nos?.length);
  return <Panel title="订单跟进">
    <div className="overview-summary"><Package size={17} aria-hidden="true" /><span>需要跟进</span><strong>{orders.length}</strong><span>单</span></div>
    {orders.length ? <div className="overview-table"><BusinessTable id="orders" rows={orders} rowKey="sales_order_no" columns={[
      { title: '订单号', dataIndex: 'sales_order_no', ellipsis: true,
        render: (_, item) => <Typography.Text copyable={{ text: item.sales_order_no }}><ItemButton selected={selected?.type === 'order' && selected.key === item.sales_order_no}
          onClick={() => onSelect({ type: 'order', key: item.sales_order_no })}>{item.sales_order_no}</ItemButton></Typography.Text> },
      { title: '正式交期', dataIndex: 'promised_date', render: (_, item) => tableDate(item.promised_date) },
      { title: '未发件数', dataIndex: 'unshipped_quantity', align: 'right',
        sorter: (a, b) => Number(a.unshipped_quantity) - Number(b.unshipped_quantity), render: (_, item) => number(item.unshipped_quantity) },
      { title: '状态', key: 'labels', render: (_, item) => <div className="overview-states">
        {item.labels.map((label) => <StateLabel key={label} status={label} />)}
        {!!item.review_sources?.length && <span className="muted">订单归属待核对</span>}
        {!!item.review_shipment_nos?.length && <span className="muted">出库记录待核对</span>}
      </div> },
    ]} /></div> : <p className="overview-empty">{data.mapping_version_id ? '当前没有需要跟进的订单。' : '完成经营数据映射后，可查看订单跟进。'}</p>}
    {data.work_orders.length > 0 && <div className="overview-work">
      <h3>合产工单</h3>
      <ul>{data.work_orders.map((work) => <li key={work.work_order_no}>
        <ItemButton selected={selected?.type === 'work' && selected.key === work.work_order_no}
          onClick={() => onSelect({ type: 'work', key: work.work_order_no })}>{work.work_order_no}</ItemButton>
        <span>完工 {quantity(work.completed_quantity)}</span>
        {work.unallocated_label && <span>{work.unallocated_label} {quantity(work.unallocated_quantity)}</span>}
      </li>)}</ul>
    </div>}
  </Panel>;
}

function ReceivableList({ data, onSelect, selected }: ListProps) {
  const count = data.receivables.filter((row) => row.status !== '已结清').length;
  return <Panel title="回款催收">
    <div className="overview-summary"><Wallet size={17} aria-hidden="true" /><span>需要跟进</span><strong>{count}</strong><span>份合同</span></div>
    {data.receivables.length ? <div className="overview-table"><BusinessTable id="receivables" rows={data.receivables} rowKey="id" columns={[
      { title: '合同号', dataIndex: 'contract_no', ellipsis: true,
        render: (_, row) => <Typography.Text copyable={{ text: row.contract_no }}><ItemButton selected={selected?.type === 'receivable' && selected.key === row.id}
          onClick={() => onSelect({ type: 'receivable', key: row.id })}>{row.contract_no}</ItemButton></Typography.Text> },
      { title: '到期日', dataIndex: 'due_date', render: (_, row) => row.due_date ?? '—' },
      { title: '未收金额', dataIndex: 'outstanding_amount', align: 'right',
        sorter: (a, b) => Number(a.outstanding_amount) - Number(b.outstanding_amount), render: (_, row) => amount(row.outstanding_amount) },
      { title: '状态', dataIndex: 'status', render: (_, row) => row.status && <StateLabel status={row.status} /> },
    ]} /></div> : <p className="overview-empty">{data.mapping_version_id ? '当前没有回款记录需要展示。' : '完成经营数据映射后，可查看回款催收。'}</p>}
    {!!data.monitored_receivables?.length && <div className="overview-work"><h3>已补录、待进入预警期</h3>
      <ul>{data.monitored_receivables.map((row) => <li key={row.id}>
        <ItemButton selected={selected?.type === 'receivable' && selected.key === row.id}
          onClick={() => onSelect({ type: 'receivable', key: row.id })}>{row.contract_no}</ItemButton>
        <span>到期日 {tableDate(row.due_date)}</span>
      </li>)}</ul>
    </div>}
  </Panel>;
}

function Facts({ items }: { items: [string, ReactNode][] }) {
  return <dl className="overview-facts">{items.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value}</dd></div>)}</dl>;
}

function OrderDetail({ item }: { item: Order }) {
  const reviewSources = item.review_sources ?? [];
  const reviewShipments = item.review_shipment_nos ?? [];
  return <div className="overview-detail-stack">
    {reviewSources.length > 0 ? <section>
      <h3>待核对的订单原件</h3>
      <p className="overview-note">请按落仓批次和原单号核对订单。核对前暂不汇总订单数量或归集出库记录。</p>
      {reviewSources.map((source, index) => <div
        key={`${source.batch_id}/${source.raw_doc_no}/${index}`} className="overview-evidence">
        <Facts items={[[ '落仓批次', source.batch_id ], [ '原单号', source.raw_doc_no ],
          [ '原件交期', source.promised_date ?? '—' ], [ '原件数量', quantity(source.order_quantity) ]]} />
      </div>)}
    </section> : <>
      <Facts items={[[ '正式交期', item.promised_date ?? '—' ], [ '订单数量', quantity(item.order_quantity) ],
        [ '未发数量', quantity(item.unshipped_quantity) ]]} />
      {item.labels.includes('缺签收凭据') && <p className="overview-note">缺签收凭据本身不判延期。</p>}
      {(item.shipments.length > 0 || reviewShipments.length === 0) && <section>
        <h3>发货与签收</h3>
        {item.shipments.length === 0 && <p className="muted">暂无出库凭据。</p>}
        {item.shipments.map((shipment, index) => <div key={`${shipment.shipment_no}/${index}`} className="overview-evidence">
          <p className="overview-evidence-key">{shipment.shipment_no}</p>
          <Facts items={[[ '出库日', shipment.shipped_date ?? '—' ], [ '出库', quantity(shipment.shipped_quantity) ],
            [ '签收', quantity(shipment.signed_quantity) ], [ '发收差额', quantity(shipment.difference_quantity) ],
            [ '签收日', shipment.signed_date ?? '—' ]]} />
        </div>)}
      </section>}
      {!!reviewShipments.length && <section>
        <h3>出库记录待核对</h3>
        <ul className="overview-allocations">{reviewShipments.map((number) => <li key={number}>{number}</li>)}</ul>
      </section>}
    </>}
    {Boolean(item.reference_letters?.length) && <section><h3>参考函件</h3>
      {item.reference_letters?.map((letter, index) => <div className="overview-evidence" key={`${letter.reference_no}/${index}`}>
        <p className="overview-evidence-key">{letter.reference_no}</p>
        <p>{letter.label}{letter.proposed_date && ` · 拟交期 ${letter.proposed_date}`}</p>
      </div>)}
    </section>}
  </div>;
}

function WorkDetail({ item }: { item: WorkOrder }) {
  return <div className="overview-detail-stack">
    <Facts items={[[ '总完工量', quantity(item.completed_quantity) ], [ '分配待定', quantity(item.unallocated_quantity) ]]} />
    {item.review_order_nos?.length ? <section>
      <h3>分配归属待核对</h3>
      <ul className="overview-allocations">{item.review_order_nos.map((number) => <li key={number}>{number}</li>)}</ul>
    </section> : null}
    <section><h3>已明确分配</h3>
      {item.allocations.length ? <ul className="overview-allocations">
        {item.allocations.map((row, index) => <li key={`${row.sales_order_no}/${index}`}><span>{row.sales_order_no}</span>{quantity(row.allocated_quantity)}</li>)}
      </ul> : <p className="muted">暂无明确分配记录。</p>}
    </section>
  </div>;
}

function ReceivableDetail({ item, api, transfer, refresh }: {
  item: Receivable; api: Api; transfer: AnalyticsApi; refresh: () => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const [historyOpen, setHistory] = useState(false);
  const [revision, setRevision] = useState(0);
  const [downloadError, setDownloadError] = useState<string>();
  const downloadController = useRef<AbortController>(null);
  useEffect(() => () => downloadController.current?.abort(), []);
  const load = useResource<SupplementRevision[]>(api, historyOpen || (editing && item.source)
    ? `${supplementPath(item.id)}/history` : null, revision);
  const readyToEdit = !item.source || Boolean(load.value?.length);

  async function download(attachment: SupplementAttachment) {
    downloadController.current?.abort();
    const controller = new AbortController();
    downloadController.current = controller;
    setDownloadError(undefined);
    try {
      await transfer.download(item.id, attachment, controller.signal);
    } catch (error) {
      if (!controller.signal.aborted) setDownloadError(errorMessage(error));
    }
  }

  return <div className="overview-detail-stack">
    <Facts items={[[ '到期日', item.due_date ?? '—' ], [ '实际触发日', item.trigger_date ?? '—' ],
      [ '付款节点', item.payment_node ?? '—' ], [ '累计已收', amount(item.paid_amount) ],
      [ '尚未收齐', amount(item.outstanding_amount) ],
      ...(item.prepayment_status ? [['预付款', item.prepayment_status] as [string, string]] : [])]} />
    {!!item.missing_items.length && <section><h3>待补依据</h3><ul className="overview-missing">
      {item.missing_items.map((missing) => <li key={missing}>{missingLabel[missing]}</li>)}
    </ul></section>}
    {item.source && <p className="overview-note">
      {item.missing_items.includes('contract_signed_date') ? '历史补录' : item.source.label}
      {' · '}{item.source.username}{' · '}{supplementDate(item.source.created_at)}
    </p>}
    <div className="overview-actions">
      {item.can_supplement && <Button variant="primary" onClick={() => {
        setRevision((value) => value + 1);
        setEditing(true);
      }}>补充结算依据</Button>}
      {item.source && <Button aria-expanded={historyOpen} onClick={() => setHistory(!historyOpen)}>补录历史</Button>}
    </div>
    {historyOpen && <ResourceState state={load}>{(revisions) => <section className="overview-history">
      <h3>补录历史</h3><Feedback error={downloadError} />
      {revisions.map((saved) => <div key={saved.id} className="overview-evidence">
        <h4>第 {saved.version} 次补录</h4>
        <p>{saved.username} · {supplementDate(saved.created_at)}</p><p>{saved.explanation}</p>
        <Facts items={[[ '到期日', saved.due_date ?? '—' ], [ '实际触发日', saved.trigger_date ?? '—' ],
          [ '付款节点', saved.payment_node ?? '—' ], [ '确认应收金额', amount(saved.confirmed_amount) ]]} />
        {saved.attachments.map((attachment) =>
          <Button key={attachment.id} onClick={() => void download(attachment)}>{attachment.filename}</Button>)}
      </div>)}
    </section>}</ResourceState>}
    {editing && (readyToEdit
      ? <SupplementForm item={item} saved={load.value?.[0]} transfer={transfer}
        close={() => setEditing(false)}
        onSaved={async () => { setEditing(false); setRevision((value) => value + 1); await refresh(); }} />
      : <FormDrawer title="补充结算依据" className="overview-modal" onDismiss={() => setEditing(false)}>
        {load.error || load.value
          ? <Feedback error={load.error ?? '补录记录已更新，请重新打开合同。'} />
          : <p className="muted" role="status">正在读取最新补录依据…</p>}
        <div className="form-actions"><Button onClick={() => setEditing(false)}>关闭</Button></div>
      </FormDrawer>)}
  </div>;
}

function SupplementForm({ item, saved, transfer, close, onSaved }: {
  item: Receivable; saved?: SupplementRevision; transfer: AnalyticsApi;
  close: () => void; onSaved: () => Promise<void>;
}) {
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [removed, setRemoved] = useState<number[]>([]);
  const filesRef = useRef<HTMLInputElement>(null);
  const saveController = useRef<AbortController>(null);
  useEffect(() => () => saveController.current?.abort(), []);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const text = (name: string) => String(values.get(name) ?? '').trim() || undefined;
    const explanation = text('explanation');
    if (!explanation) return setError('请填写一句话情况说明');
    const retained = saved?.attachments.filter(({ id }) => !removed.includes(id)).map(({ id }) => id);
    const basis: SupplementInput = {
      base_version: saved?.version ?? 0,
      due_date: text('due_date'), trigger_date: text('trigger_date'), payment_node: text('payment_node'),
      confirmed_amount: text('confirmed_amount'), explanation, attachment_ids: retained,
    };
    const files = Array.from(filesRef.current?.files ?? []);
    setSaving(true);
    setError(undefined);
    const controller = new AbortController();
    saveController.current = controller;
    try {
      await transfer.save(item.id, basis, files, controller.signal);
      if (!controller.signal.aborted) await onSaved();
    } catch (error) {
      if (!controller.signal.aborted) setError(errorMessage(error));
    } finally {
      setSaving(false);
    }
  }
  return <FormDrawer title="补充结算依据" className="overview-modal" onDismiss={saving ? undefined : close}>
    <form onSubmit={(event) => void save(event)} className="overview-form">
      <p className="muted">合同 {item.contract_no}</p>
      <div className="overview-form-grid">
        <Field label="到期日"><input name="due_date" type="date" defaultValue={saved?.due_date ?? item.due_date ?? ''} /></Field>
        <Field label="实际触发日期"><input name="trigger_date" type="date" defaultValue={saved?.trigger_date ?? item.trigger_date ?? ''} /></Field>
        <Field label="付款节点"><input name="payment_node" defaultValue={saved?.payment_node ?? item.payment_node ?? ''} maxLength={240} /></Field>
        <Field label="确认应收金额（元）"><input name="confirmed_amount" inputMode="decimal" /></Field>
      </div>
      <Field label="一句话情况说明"><input name="explanation" required maxLength={500} /></Field>
      <Field label="附件（选填）" hint="支持 Word、PDF、截图及扫描件，单份最多 5 MB。">
        <input ref={filesRef} type="file" accept=".doc,.docx,.pdf,.png,.jpg,.jpeg,.tif,.tiff,.webp" multiple />
      </Field>
      {saved?.attachments.filter(({ id }) => !removed.includes(id)).map((attachment) =>
        <div key={attachment.id} className="overview-attachment">
          <span>{attachment.filename}</span>
          <Button onClick={() => setRemoved([...removed, attachment.id])}>从本次补录移除</Button>
        </div>)}
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss onClick={close} disabled={saving}>取消</Button>
        <Button variant="primary" type="submit" disabled={saving}>保存</Button>
      </div>
    </form>
  </FormDrawer>;
}

function WarningSettings({ initial, pending, error, save, close }: {
  initial: number; pending: boolean; error?: string; save: (days: number) => Promise<void>; close: () => void;
}) {
  const [days, setDays] = useState(String(initial));
  const valid = /^[0-9]+$/.test(days) && Number.isSafeInteger(Number(days)) && Number(days) > 0;
  return <FormDrawer title="经营预警设置" className="overview-modal" onDismiss={pending ? undefined : close}>
    <form className="overview-form" onSubmit={(event) => { event.preventDefault(); if (valid) void save(Number(days)); }}>
      <p>订单交期和合同回款共用此预警天数。</p>
      <div className="overview-presets" role="group" aria-label="快捷天数">
        {[7, 15, 30, 60, 90].map((day) => <Button key={day} aria-pressed={days === String(day)}
          onClick={() => setDays(String(day))}>{day} 天</Button>)}
      </div>
      <Field label="提前预警天数"><input value={days} onChange={(event) => setDays(event.target.value)} type="text" inputMode="numeric" required /></Field>
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss onClick={close} disabled={pending}>取消</Button>
        <Button variant="primary" type="submit" disabled={pending || !valid}>保存预警设置</Button>
      </div>
    </form>
  </FormDrawer>;
}
