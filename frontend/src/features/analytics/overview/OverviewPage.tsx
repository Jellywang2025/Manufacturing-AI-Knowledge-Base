import { QueryClientContext, useQuery } from '@tanstack/react-query';
import { Typography } from 'antd';
import { EmptyJourney, NextStepLink, type NextStep } from '../../../components/empty/EmptyJourney';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { paths } from '../../../routes/registry';
import { contractQuery } from '../../knowledge/contracts/api';
import { scopedBusinessLink } from '../playbook/analysis-target';
import { OverviewGrid } from './OverviewGrid';
import { CalendarClock, ChevronRight, Package, Wallet } from 'lucide-react';
import { useContext, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, type Api, errorMessage, scopedSignal } from '../../../lib/api';
import { makeQueryClient, useMutation, useResource } from '../../../lib/use-resource';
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
type Risk = 'delayed' | 'overdue' | 'insufficient' | 'unallocated';
const standaloneOverviewClient = makeQueryClient();
const risks = new Set<string>(['delayed', 'overdue', 'insufficient', 'unallocated']);

type Props = {
  api: Api; token: string; workspaceId: number | null; signal?: AbortSignal; logout: () => void;
  canRead: boolean; canConfigure: boolean; isFde?: boolean;
  canAnalyze?: boolean; canAnalyzeReceivables?: boolean; canPreviewContract?: boolean; canSupplement?: boolean;
  configureMapping?: NextStep; authorityKey?: string; inbox?: ReactNode;
};

export function OverviewPage(props: Props) {
  const { api, authorityKey } = props;
  const scope = useMemo(() => ({ key: authorityKey, api: ((path, options) => api(path, options)) as Api }), [api, authorityKey]);
  const sessionKey = JSON.stringify([scope.key, props.workspaceId, props.canRead]);
  return <OverviewSession key={sessionKey} {...props} api={scope.api} />;
}

function OverviewSession({
  api, token, workspaceId, logout, canRead, canConfigure, isFde, signal, canAnalyze, canAnalyzeReceivables,
  canPreviewContract, canSupplement, configureMapping, inbox,
}: Props) {
  const mutation = useMutation();
  const [selection, setSelection] = useState<Selection>();
  const [search, , setSearch] = useOptionalSearch();
  const requestedWorkspace = search.get('workspace');
  const orderNumber = search.get('sales_order_no');
  const requestedReceivable = search.getAll('receivable_id');
  const receivableId = requestedReceivable[0];
  const invalidReceivableLink = requestedReceivable.length > 0 && (
    requestedReceivable.length !== 1 || !receivableId || receivableId.length > 705 ||
    /\p{Cc}/u.test(receivableId) || search.has('sales_order_no') || search.getAll('workspace').length !== 1
  );
  const workspaceError = invalidReceivableLink ? '回款原单链接无效。'
    : requestedWorkspace !== null && requestedWorkspace !== String(workspaceId ?? '')
    ? '无法访问链接指定的企业工作空间'
    : isFde && requestedWorkspace === null && orderNumber ? '链接缺少企业工作空间，请重新选择订单。' : undefined;
  const selected: Selection | undefined = receivableId ? { type: 'receivable', key: receivableId }
    : orderNumber ? { type: 'order', key: orderNumber } : selection;
  const riskValue = search.get('risk');
  const risk = riskValue && risks.has(riskValue) ? riskValue as Risk : undefined;
  const [settings, setSettings] = useState(false);
  const [pendingPriority, setPriority] = useState<Priority>();
  const [denied, setDenied] = useState<string>();
  const [missingOrder, setMissingOrder] = useState(false);
  const session = useId();
  const client = useContext(QueryClientContext) ?? standaloneOverviewClient;
  const queryKey = useMemo(() => ['analytics-overview', session, workspaceId, receivableId], [receivableId, session, workspaceId]);
  const canLoad = canRead && workspaceId !== null && !workspaceError && !denied;
  const latest = useQuery({
    queryKey, enabled: canLoad, refetchOnWindowFocus: true,
    queryFn: async ({ signal: request }) => {
      const current = scopedSignal(signal, request);
      const path = receivableId ? overviewPath + '?' + new URLSearchParams({ receivable_id: receivableId }) : overviewPath;
      const value = await api<Overview>(path, { signal: current });
      current.throwIfAborted();
      return value;
    },
  }, client);
  const state = {
    value: canLoad && !latest.isError ? latest.data : undefined,
    error: latest.isError ? errorMessage(latest.error) : undefined,
    pending: latest.isPending,
  };
  // 刷新和导出更新同一份授权概览，避免晚到的刷新恢复旧表格。
  const { refetch } = latest;
  const loadedRevision = useRef(mutation.revision);
  useEffect(() => {
    if (loadedRevision.current === mutation.revision || !canLoad) return;
    loadedRevision.current = mutation.revision;
    void refetch();
  }, [canLoad, mutation.revision, refetch]);

  async function loadForExport() {
    if (!canLoad) return undefined;
    const refreshed = await refetch({ cancelRefetch: true, throwOnError: true });
    return refreshed.data;
  }
  const transfer = useMemo(() => createAnalyticsApi(api, token, workspaceId, logout, signal), [api, token, workspaceId, logout, signal]);
  const detailRef = useRef<HTMLDivElement>(null);
  const data = workspaceError || state.error ? undefined : state.value;
  const priority = pendingPriority ?? data?.priority;

  async function changePriority(next: Priority) {
    await mutation.run(async () => {
      await api(overviewPath + '/preference', { method: 'PUT', body: { priority: next }, signal });
      if (!signal?.aborted) setPriority(next);
    }, '');
  }

  async function saveWarning(days: number) {
    await mutation.run(async () => {
      await api(overviewPath + '/settings', { method: 'PUT', body: { warning_days: days }, signal });
      if (!signal?.aborted) setSettings(false);
    }, '预警天数已更新');
  }

  function select(next?: Selection) {
    setMissingOrder(false);
    setSelection(next?.type === 'order' ? undefined : next);
    if (!orderNumber && !receivableId && next?.type !== 'order') return;
    const params = new URLSearchParams(search);
    params.delete('receivable_id');
    if (next?.type === 'order') {
      params.set('sales_order_no', next.key);
      if (workspaceId !== null) params.set('workspace', String(workspaceId));
    }
    else params.delete('sales_order_no');
    setSearch(params);
  }

  function changeRisk(next: Risk) {
    setMissingOrder(false);
    setSelection(undefined);
    const params = new URLSearchParams(search);
    for (const key of ['sales_order_no', 'receivable_id', 'orders.page', 'receivables.page', 'work.page']) params.delete(key);
    if (risk === next) params.delete('risk');
    else params.set('risk', next);
    setSearch(params);
  }

  const revoked = latest.error instanceof ApiError && (latest.error.status === 401 || latest.error.status === 403);
  useEffect(() => {
    if (!revoked || denied) return;
    setDenied(errorMessage(latest.error));
    setSelection(undefined);
    setSettings(false);
    client.removeQueries({ queryKey, exact: true });
    if (orderNumber || receivableId) {
      const params = new URLSearchParams(search);
      params.delete('sales_order_no');
      params.delete('receivable_id');
      setSearch(params);
    }
  }, [client, denied, latest.error, orderNumber, queryKey, receivableId, revoked, search, setSearch]);

  const orders = selected?.type === 'order' ? data?.orders.filter((row) => row.sales_order_no === selected.key) : undefined;
  const order = orders?.length === 1 ? orders[0] : undefined;
  const work = selected?.type === 'work' ? data?.work_orders.find((row) => row.work_order_no === selected.key) : undefined;
  let receivable: Receivable | undefined;
  if (selected?.type === 'receivable' && data) {
    if (receivableId) {
      if (!latest.isFetching && data.target_receivable?.id === receivableId) receivable = data.target_receivable;
    } else {
      receivable = [...data.receivables, ...(data.monitored_receivables ?? [])].find((row) => row.id === selected.key);
    }
  }
  useEffect(() => {
    if (order || work || receivable) detailRef.current?.focus({ preventScroll: true });
  }, [order, work, receivable]);
  useEffect(() => {
    if (!data || order || work || receivable) return;
    if (orderNumber) {
      setMissingOrder(true);
      const params = new URLSearchParams(search);
      params.delete('sales_order_no');
      setSearch(params);
    } else if (selection) {
      setSelection(undefined);
    }
  }, [data, order, orderNumber, receivable, search, selection, setSearch, work]);

  return <div className="page-stack overview">
    <div className="page-heading overview-heading">
      <h1>经营预警概览</h1>
      <div className="overview-window">
        {data && <span><CalendarClock size={15} aria-hidden="true" /> 提前 {data.warning_days} 天预警</span>}
        {canRead && canConfigure && workspaceId !== null && !workspaceError && !denied && <Button onClick={() => setSettings(true)}>预警设置</Button>}
      </div>
    </div>
    {workspaceError ? <Feedback error={workspaceError} />
      : !workspaceId ? <EmptyJourney description="请选择企业工作空间。" />
      : !canRead ? <Feedback error="当前账号暂无经营预警查看权限。" />
        : denied ? <Feedback error={denied} />
          : <ResourceState state={state}>{(value) => {
            const list = { data: value, loadForExport, signal, risk, onSelect: select, selected };
            const orderList = <OrderList key="order" {...list} />;
            const paymentList = <ReceivableList key="receivable" {...list} />;
            const lists = priority === 'receivables_first' ? [paymentList, orderList] : [orderList, paymentList];
            return <>
              <RiskCards data={value} active={risk} onSelect={changeRisk} />
              {inbox}
              <div className="overview-toolbar" role="group" aria-label="首页置顶视角">
                <Button aria-pressed={priority === 'order_first'} disabled={mutation.pending} onClick={() => void changePriority('order_first')}>订单跟进优先</Button>
                <Button aria-pressed={priority === 'receivables_first'} disabled={mutation.pending} onClick={() => void changePriority('receivables_first')}>回款催收优先</Button>
                {risk && <Button onClick={() => changeRisk(risk)}>清除风险筛选</Button>}
              </div>
              {!settings && <Feedback {...mutation.result} />}
              {(missingOrder || (orderNumber && !order)) && <Feedback error="当前范围内无法唯一定位指定订单。" />}
              {receivableId && !latest.isFetching && !receivable && <Feedback error="当前范围内无法查看指定回款原单。" />}
              {value.mapping_version_id == null ? <EmptyJourney description="完成经营数据映射后即可查看预警。"
                action={configureMapping} /> : <div className="overview-lists">
                {risk === 'delayed' ? orderList : risk === 'overdue' || risk === 'insufficient' ? paymentList
                  : risk === 'unallocated' ? <Panel title="合产工单"><WorkOrderGrid {...list} /></Panel> : lists}
              </div>}
              {(order || work || receivable) && <WorkbenchDrawer title="经营单据明细" size="detail" inline
                onDismiss={() => select()} hideClose className="overview-detail">
                <div ref={detailRef} tabIndex={-1}>
                  <div className="panel-heading overview-detail-heading">
                    <h2>{order ? '订单 ' + order.sales_order_no : work ? '工单 ' + work.work_order_no : '合同 ' + receivable?.contract_no}</h2>
                    <Button onClick={() => select()}>关闭</Button>
                  </div>
                  <div className="panel-body">
                    {order && <>
                      {canAnalyze && <div className="overview-actions"><NextStepLink action={{
                        to: scopedBusinessLink(paths.playbook, new URLSearchParams({ sales_order_no: order.sales_order_no }), workspaceId),
                        label: '进入场景归因',
                      }} /></div>}
                      <OrderDetail item={order} />
                    </>}
                    {work && <WorkDetail item={work} />}
                    {receivable && <ReceivableDetail
                      key={[receivable.id, receivable.can_supplement, Boolean(receivable.source)].join(':')}
                      item={receivable} api={api} transfer={transfer} workspaceId={workspaceId}
                      canPreviewContract={canPreviewContract} canAnalyze={canAnalyzeReceivables} canSupplement={canSupplement}
                      refresh={async () => { await mutation.run(async () => {}, '结算依据已保存'); }} />}
                  </div>
                </div>
              </WorkbenchDrawer>}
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

function RiskCards({ data, active, onSelect }: { data: Overview; active?: Risk; onSelect: (risk: Risk) => void }) {
  if (!data.kpis || data.mapping_version_id == null) return null;
  const { kpis } = data;
  const cards: { risk: Risk; label: string; value: Amount | null; unit: string }[] = [
    { risk: 'delayed', label: '已确认延期单数', value: kpis.confirmed_delayed_order_count, unit: '单' },
    { risk: 'overdue', label: '已确认逾期总额', value: kpis.confirmed_overdue_amount, unit: '元' },
    { risk: 'insufficient', label: '资料不足待补总额', value: kpis.insufficient_evidence_amount, unit: '元' },
    { risk: 'unallocated', label: '合产未分配件数', value: kpis.unallocated_production_quantity, unit: '件' },
  ];
  return <div className="overview-kpis" role="group" aria-label="经营风险">
    {cards.map(({ risk, label, value, unit }) => <Button key={risk} className="overview-kpi"
      aria-pressed={active === risk} onClick={() => onSelect(risk)}>
      <span>{label}</span><span className="overview-kpi-value"><strong>{number(value)}</strong>{value != null && <span> {unit}</span>}</span>
    </Button>)}
  </div>;
}

function CopyableNumber({ value, selected, onClick }: { value: string; selected: boolean; onClick: () => void }) {
  return <Typography.Text copyable={{ text: value }}><ItemButton selected={selected} onClick={onClick}>{value}</ItemButton></Typography.Text>;
}

const orderLabels = ['已确认延期', '临期未发齐', '发收有差异', '缺签收凭据',
  '订单归属待核对', '出库记录待核对'];
const receivableStatuses = ['已确认逾期', '即将到期', '资料不足·待补依据', '已结清'];

function orderStates(item: Order) {
  return [...item.labels, ...(item.review_sources?.length ? ['订单归属待核对'] : []),
    ...(item.review_shipment_nos?.length ? ['出库记录待核对'] : [])];
}

type ListProps = {
  data: Overview;
  loadForExport: () => Promise<Overview | undefined>;
  signal?: AbortSignal;
  risk?: Risk;
  onSelect: (item: Selection) => void;
  selected?: Selection;
};

function OrderList({ data, loadForExport, signal, risk, onSelect, selected }: ListProps) {
  const selectRows = (overview: Overview) => overview.orders.filter((item) =>
    risk === 'delayed' ? item.labels.includes('已确认延期') : orderStates(item).length > 0);
  return <Panel title="订单跟进">
    <div className="overview-summary"><Package size={17} aria-hidden="true" /><span>需要跟进</span>
      <strong>{selectRows(data).length}</strong><span>单</span></div>
    <OverviewGrid id="orders" data={data} loadForExport={loadForExport} signal={signal} selectRows={selectRows} rowKey="sales_order_no"
      filters={{ label: '订单标签', options: orderLabels, values: orderStates }}
      empty="没有符合条件的订单。" columns={[
        { title: '订单号', key: 'sales_order_no', value: (item) => item.sales_order_no,
          cell: (item) => <CopyableNumber value={item.sales_order_no}
            selected={selected?.type === 'order' && selected.key === item.sales_order_no}
            onClick={() => onSelect({ type: 'order', key: item.sales_order_no })} /> },
        { title: '正式交期', key: 'promised_date', value: (item) => item.promised_date,
          cell: (item) => tableDate(item.promised_date) },
        { title: '未发件数', key: 'unshipped_quantity', value: (item) => item.unshipped_quantity, numeric: true },
        { title: '状态', key: 'labels', value: (item) => orderStates(item).join('、'),
          cell: (item) => <div className="overview-states">{orderStates(item).map((label) =>
            <StateLabel key={label} status={label} />)}</div> },
      ]} />
    {!risk && data.work_orders.length > 0 && <div className="overview-work">
      <h3>合产工单</h3>
      <WorkOrderGrid {...{ data, loadForExport, signal, onSelect, selected }} />
    </div>}
  </Panel>;
}

function WorkOrderGrid({ data, loadForExport, signal, risk, onSelect, selected }: ListProps) {
  return <OverviewGrid id="work" data={data} loadForExport={loadForExport} signal={signal}
    selectRows={(overview) => risk === 'unallocated'
      ? overview.work_orders.filter((work) => Number(work.unallocated_quantity) > 0) : overview.work_orders}
    rowKey="work_order_no" empty="没有符合条件的合产工单。" columns={[
      { title: '工单号', key: 'work_order_no', value: (work) => work.work_order_no,
        cell: (work) => <CopyableNumber value={work.work_order_no}
          selected={selected?.type === 'work' && selected.key === work.work_order_no}
          onClick={() => onSelect({ type: 'work', key: work.work_order_no })} /> },
      { title: '完工件数', key: 'completed_quantity', value: (work) => work.completed_quantity, numeric: true,
        cell: (work) => quantity(work.completed_quantity) },
      { title: '未分配件数', key: 'unallocated_quantity', value: (work) => work.unallocated_quantity, numeric: true,
        cell: (work) => quantity(work.unallocated_quantity) },
      { title: '状态', key: 'unallocated_label', value: (work) => work.unallocated_label,
        cell: (work) => work.unallocated_label ? <StateLabel status={work.unallocated_label} /> : '—' },
    ]} />;
}

function ReceivableList({ data, loadForExport, signal, risk, onSelect, selected }: ListProps) {
  const selectRows = (overview: Overview) => overview.receivables.filter(({ status }) => {
    if (risk === 'overdue') return status === '已确认逾期';
    if (risk === 'insufficient') return status === '资料不足·待补依据';
    return true;
  });
  const count = selectRows(data).filter((row) => row.status !== '已结清').length;
  return <Panel title="回款催收">
    <div className="overview-summary"><Wallet size={17} aria-hidden="true" /><span>需要跟进</span><strong>{count}</strong><span>份合同</span></div>
    <OverviewGrid id="receivables" data={data} loadForExport={loadForExport} signal={signal} selectRows={selectRows} rowKey="id"
      filters={{ label: '回款状态', options: receivableStatuses, values: (row) => row.status ? [row.status] : [] }}
      empty="没有符合条件的回款记录。" columns={[
        { title: '合同号', key: 'contract_no', value: (row) => row.contract_no,
          cell: (row) => <CopyableNumber value={row.contract_no}
            selected={selected?.type === 'receivable' && selected.key === row.id}
            onClick={() => onSelect({ type: 'receivable', key: row.id })} /> },
        { title: '到期日', key: 'due_date', value: (row) => row.due_date },
        { title: '未收金额', key: 'outstanding_amount', value: (row) => row.outstanding_amount, numeric: true,
          cell: (row) => amount(row.outstanding_amount) },
        { title: '状态', key: 'status', value: (row) => row.status,
          cell: (row) => row.status ? <StateLabel status={row.status} /> : '—' },
      ]} />
    {!risk && !!data.monitored_receivables?.length && <div className="overview-work"><h3>已补录、待进入预警期</h3>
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

function ReceivableDetail({ item, api, transfer, refresh, canAnalyze, canPreviewContract, canSupplement, workspaceId }: {
  item: Receivable; api: Api; transfer: AnalyticsApi; refresh: () => Promise<void>;
  canAnalyze?: boolean; canPreviewContract?: boolean; canSupplement?: boolean;
  workspaceId: number | null;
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
  const mayEdit = canSupplement && item.can_supplement;
  const originalQuery = new URLSearchParams(contractQuery(item.contract_no, item.id));
  originalQuery.set('preview', '1');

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
      {canPreviewContract && <NextStepLink action={{ to: scopedBusinessLink(paths.contracts, originalQuery, workspaceId),
        label: '查看关联合同原文' }} />}
      {canAnalyze && <NextStepLink action={{ to: scopedBusinessLink(paths.playbook,
        new URLSearchParams(contractQuery(item.contract_no, item.id)), workspaceId),
        label: '进入场景归因' }} />}
      {mayEdit && <Button variant="primary" onClick={() => {
        setRevision((value) => value + 1);
        setEditing(true);
      }}>在线补录依据</Button>}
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
    {editing && mayEdit && (readyToEdit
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
