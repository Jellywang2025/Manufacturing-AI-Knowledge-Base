import { Activity } from 'lucide-react';
import { useCallback, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { useLocation } from 'react-router-dom';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { scopedSignal, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { useHistoryRecheck, useHistoryRequestApi } from '../../history/use-history-recheck';
import { publishPermission, readinessPath, type Readiness, type RepairCode } from '../../mcp-services/api';
import type { Profile, Workspace } from '../../system/types';
import { createIngestionTransfer, type IngestionTransfer } from '../extract-and-load/api';
import { countText, gaps, gapTypes, percent, quality, type DataGap, type QualityIssue, type QualityRun } from './api';
import { GapLedger, type GapCompletion, type GapPermissions, type GapRepairFact } from './GapLedger';
import { Inspection } from './Inspection';
import { ReconciliationPanel } from './ReconciliationPanel';
import { RemediationPanel } from './RemediationPanel';

const time = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
const unavailable = '无法查看指定的数据缺口修复目标。';
const forbidden = '当前权限无法查看该数据缺口修复目标。';
const repairKeys = ['repairCode', 'gapId', 'repairRef'];

type RepairAddress = { code: RepairCode; workspaceId: number } & ({ id: number } | { ref: string });

function repairAddress(search: URLSearchParams, workspaceId: number): RepairAddress | undefined {
  const keys = ['section', 'gapStatus', 'workspace', ...repairKeys];
  if (keys.some((key) => search.getAll(key).length > 1) || search.get('section') !== 'gaps' ||
    search.get('gapStatus') !== 'open' || search.get('workspace') !== String(workspaceId)) return;
  const code = search.get('repairCode');
  if (!code || !Object.hasOwn(gapTypes, code) || search.has('gapId') === search.has('repairRef')) return;
  const id = search.get('gapId');
  if (id !== null) {
    if (!/^[1-9]\d*$/.test(id) || Number(id) > 2_147_483_647) return;
    return { code: code as RepairCode, workspaceId, id: Number(id) };
  }
  const ref = search.get('repairRef');
  if (code === 'custom' || !ref || !/^[A-Za-z0-9_-]{1,128}$/.test(ref)) return;
  return { code: code as RepairCode, workspaceId, ref };
}

function findRepairFact(group: NonNullable<Readiness['repair_targets']>[number], ref: string): GapRepairFact | undefined {
  const facts = group.facts?.filter((candidate) => candidate.ref === ref);
  if (facts?.length !== 1) return;
  const [fact] = facts;
  if (group.code === 'missing_receipt_date' && 'shipment_no' in fact &&
    typeof fact.shipment_no === 'string' && fact.shipment_no.trim() && typeof fact.sales_order_no === 'string' && fact.sales_order_no.trim()) {
    return { code: group.code, shipmentNo: fact.shipment_no, orderNo: fact.sales_order_no };
  }
  if (group.code === 'missing_production_allocation' && 'work_order_no' in fact &&
    typeof fact.work_order_no === 'string' && fact.work_order_no.trim()) {
    return { code: group.code, workOrderNo: fact.work_order_no };
  }
}

function RepairView({ api, address, transfer, permissions, signal }: {
  api: Api; address: RepairAddress; transfer: IngestionTransfer; permissions: GapPermissions; signal?: AbortSignal;
}) {
  // 每次精确落点都独立回读，不能借用发起页或另一个落点的查询结果。
  const read = useHistoryRequestApi(api);
  const [revision, setRevision] = useState(0);
  const [visible, setVisible] = useState(() => document.visibilityState !== 'hidden');
  const [completion, setCompletion] = useState<GapCompletion | 'pending'>();
  const writable = useRef(false);
  const canInteract = useCallback(() => writable.current, []);
  const templateScope = useRef<AbortController>(undefined);
  const cancelTemplate = useCallback(() => {
    templateScope.current?.abort();
    templateScope.current = undefined;
  }, []);
  function beginTemplate() {
    templateScope.current ??= new AbortController();
    return scopedSignal(signal, templateScope.current.signal);
  }
  const setCompletionPending = useCallback((pending: boolean) => {
    setCompletion((current) => pending ? 'pending' : current === 'pending' ? undefined : current);
  }, []);
  const refresh = useCallback((receipt?: GapCompletion) => {
    writable.current = false;
    cancelTemplate();
    if (receipt) setCompletion(receipt);
    setVisible(document.visibilityState !== 'hidden');
    setRevision((current) => current + 1);
  }, [cancelTemplate]);
  const hide = useCallback(() => {
    writable.current = false;
    cancelTemplate();
    setVisible(false);
  }, [cancelTemplate]);
  useHistoryRecheck(true, refresh, hide);

  const readiness = useResource<Readiness>(read, visible ? readinessPath : null, revision);
  const ready = visible && !readiness.error ? readiness.value : undefined;
  const groups = ready?.repair_targets?.filter((group) => group.code === address.code);
  const group = groups?.length === 1 ? groups[0] : undefined;
  const id = 'id' in address ? address.id : undefined;
  const listed = id !== undefined && group?.gap_ids?.filter((value) => value === id).length === 1;
  const receipt = completion === 'pending' ? undefined : completion;
  // 自己刚提交的结案或删除会从黄灯列表移除，仍须凭写入回执核对精确目标的终态和读权。
  const detailId = ready && (listed || receipt) ? id : undefined;
  const detail = useResource<DataGap & { workspace_id: number }>(read, detailId === undefined ? null : `${gaps}/${detailId}`, revision);
  const item = !detail.error && detail.value && detail.value.id === id && detail.value.workspace_id === address.workspaceId &&
    detail.value.gap_type === address.code ? detail.value : undefined;
  const selected = listed && item && (item.status === 'OPEN' || item.status === 'IN_PROGRESS') ? item : undefined;
  const fact = group && 'ref' in address ? findRepairFact(group, address.ref) : undefined;
  const waiting = !visible || (!readiness.error && !ready) ||
    (detailId !== undefined && !detail.error && detail.value === undefined);
  const denied = [readiness.errorStatus, detail.errorStatus].some((status) => status === 401 || status === 403);
  const retryable = !denied && [readiness, detail].some((result) => result.error && result.errorStatus !== 404);
  const awaitingReceipt = completion === 'pending' && !denied;
  const confirmed = detailId !== undefined && !denied && (
    (receipt === 'resolved' && item?.status === 'RESOLVED') ||
    (receipt === 'deleted' && detail.errorStatus === 404)
  );
  const interactive = !waiting && !confirmed && Boolean(selected || fact);
  useLayoutEffect(() => {
    writable.current = interactive;
    return () => {
      writable.current = false;
      cancelTemplate();
    };
  }, [interactive, revision, signal, cancelTemplate]);
  if (completion && (denied || (receipt && !waiting && !retryable && !confirmed))) setCompletion(undefined);

  const error = denied ? forbidden : retryable ? '暂时无法核验数据缺口修复目标，请重试。' : unavailable;
  return <>
    {!interactive && <Panel title="MCP 黄灯修复目标">
      {confirmed ? <Feedback message={receipt === 'resolved' ? '数据缺口已结案' : '数据缺口已删除'} />
        : awaitingReceipt && !waiting && !retryable ? <p role="status">正在等待数据缺口操作回执…</p>
        : <ResourceState state={{ error: waiting ? undefined : error }}>{() => null}</ResourceState>}
      {!waiting && retryable && <Button onClick={() => refresh()}>重新核验</Button>}
    </Panel>}
    {(interactive || waiting || retryable || awaitingReceipt) && <GapLedger api={api} transfer={transfer}
      ledger={{ value: selected ? [selected] : [] }} permissions={permissions} refresh={refresh}
      targeted repairFact={fact} suspended={!interactive} canInteract={canInteract} setCompletionPending={setCompletionPending}
      beginTemplate={beginTemplate} />}
  </>;
}

function InboxGapView({ api, scope, id, transfer, permissions }: {
  api: Api; scope: number; id: number; transfer: IngestionTransfer; permissions: GapPermissions;
}) {
  const [revision, setRevision] = useState(0);
  const detail = useResource<DataGap & { workspace_id: number }>(api, `${gaps}/${id}`, revision, false, true);
  return <ResourceState state={detail}>{(item) => {
    if (item.id !== id || item.workspace_id !== scope) return <Feedback error={unavailable} />;
    if (item.status !== 'OPEN' && item.status !== 'IN_PROGRESS') return <Feedback message="该数据缺口已办理。" />;
    return <GapLedger key={`${scope}:${id}:${permissions.canWrite}:${permissions.canUpload}`}
      api={api} transfer={transfer} ledger={{ value: [item] }} permissions={permissions}
      targeted targetTitle="待补录的数据缺口" refresh={() => setRevision((previous) => previous + 1)} />;
  }}</ResourceState>;
}

export function QualityAndGap({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const tabsId = useId();
  const location = useLocation();
  const [search, update] = useOptionalSearch();
  const section = search.get('section');
  const [serverRun, setServerRun] = useState<{ value: QualityRun; revision: number }>();
  const [qualityRevision, setQualityRevision] = useState(0);
  const [gapRevision, setGapRevision] = useState(0);
  const [issue, setIssue] = useState<QualityIssue>();
  const execute = useMutation();
  const workspaceId = workspace?.id;
  const transfer = useMemo(() => workspaceId == null ? undefined : createIngestionTransfer(token, workspaceId, logout, signal),
    [token, workspaceId, logout, signal]);
  const allows = (permission: string) => profile.is_fde_admin || profile.permissions.includes(`ingestion:${permission}`);
  const canReadQuality = allows('quality:read');
  const canRun = allows('quality:run');
  const canViewQuality = canReadQuality || canRun;
  const canConfirm = allows('quality:confirm');
  const canExport = allows('quality:export');
  const canReadGaps = allows('gap:read');
  const canWriteGaps = allows('gap:write');
  const gapPermissions = { canRead: canReadGaps, canWrite: canWriteGaps, canUpload: allows('gap:upload') };
  const canAccessGaps = gapPermissions.canRead || gapPermissions.canWrite;
  const targeted = repairKeys.some((key) => search.has(key));
  const linked = search.getAll('inboxGap');
  const linkedId = linked.length === 1 && /^[1-9]\d{0,9}$/.test(linked[0]) && Number(linked[0]) <= 2_147_483_647
    ? Number(linked[0]) : undefined;
  const regularView = !targeted && linked.length === 0;
  const canReviewRepair = canReadGaps || canWriteGaps || canReadQuality;
  const address = useMemo(() => targeted && workspaceId !== undefined
    ? repairAddress(search, workspaceId) : undefined, [search, targeted, workspaceId]);
  const latest = useResource<QualityRun | null>(api, regularView && transfer && canReadQuality ? `${quality}/checks/latest` : null, qualityRevision);
  const gapList = useResource<DataGap[]>(api, regularView && transfer && gapPermissions.canRead ? gaps : null, gapRevision);

  if (targeted) {
    if (search.get('history.panel') === '1') return null;
    const canPublish = profile.is_fde_admin || profile.permissions.includes(publishPermission);
    const allowed = address && canPublish && ('id' in address ? canReadGaps : canReviewRepair);
    const authority = JSON.stringify([location.key, address, profile.workspace_id, profile.user_id, profile.is_fde_admin,
      profile.role_ids, profile.permissions, profile.data_scope, profile.dept_id, profile.dept_descendants]);
    return <div className="page-stack quality-page">
      <header className="quality-page-header"><h1>体检与 Data Gap</h1></header>
      {transfer && address && allowed
        ? <RepairView key={authority} api={api} address={address} transfer={transfer} permissions={gapPermissions} signal={signal} />
        : <Feedback error={address && !allowed ? forbidden : unavailable} />}
    </div>;
  }
  if (linked.length > 0) {
    const address = search.getAll('workspace');
    const sameWorkspace = address.length === 1 && address[0] === String(workspaceId);
    return <div className="page-stack quality-page">
      <header className="quality-page-header"><h1>数据缺口补录</h1></header>
      {sameWorkspace && workspaceId !== undefined && linkedId !== undefined && canReadGaps && transfer
        ? <InboxGapView key={`${workspaceId}:${linkedId}:${profile.user_id}`} api={api} scope={workspaceId}
          id={linkedId} transfer={transfer} permissions={gapPermissions} />
        : <Feedback error={!canReadGaps ? forbidden : unavailable} />}
    </div>;
  }
  // 等待补录后的最新体检时，避免回退到上一轮手动体检。
  const awaitingRefreshedRun = latest.value === undefined && serverRun?.revision !== qualityRevision;
  const manualRun = awaitingRefreshedRun ? undefined : serverRun?.value;
  const run = (manualRun?.id ?? 0) > (latest.value?.id ?? 0) ? manualRun : latest.value;
  const runState = {
    value: run ?? (canReadQuality ? latest.value : null),
    error: run ? undefined : latest.error,
  };
  const tabs = [
    { key: 'details', label: '字段体检明细', visible: canViewQuality },
    { key: 'reconciliation', label: '白话核对单', visible: canReadQuality || canExport },
    { key: 'remediation', label: '源头整改建议单', visible: canReadQuality && canExport && gapPermissions.canRead },
  ].filter((item) => item.visible);
  const current = tabs.find((item) => item.key === section) ?? tabs[0];
  const needsManualRefresh = !canReadQuality && qualityRevision > 0;
  let summaryHint = needsManualRefresh ? '补录已落仓，请执行体检查看最新结果。' : '暂无体检结果。';
  if (runState.error) summaryHint = '合格率暂不可用。';
  else if (runState.value === undefined) summaryHint = '正在读取合格率…';
  const inspected = run?.dimensions.some((item) => item.total_count > 0);
  const aligned = run?.dimensions.some((item) => item.code === 'alignment' && item.total_count > 0);

  function switchTab(event: KeyboardEvent<HTMLDivElement>) {
    const index = tabs.findIndex((item) => item.key === current?.key);
    const positions: Partial<Record<string, number>> = {
      ArrowLeft: (index + tabs.length - 1) % tabs.length, ArrowRight: (index + 1) % tabs.length,
      Home: 0, End: tabs.length - 1,
    };
    const position = positions[event.key];
    const next = position === undefined ? undefined : tabs[position];
    if (!next) return;
    event.preventDefault();
    update('section', next.key);
    document.getElementById(`${tabsId}-${next.key}`)?.focus();
  }

  return <div className="page-stack quality-page">
    <header className="quality-page-header">
      <div>
        <h1>体检与 Data Gap</h1>
        {run && <p className="muted tabular">最近体检 {time.format(new Date(run.created_at))}</p>}
      </div>
      {transfer && canRun && <Button variant="primary" disabled={execute.pending} onClick={() => {
        void execute.run(async () => {
          const value = await api<QualityRun>(`${quality}/checks`, { method: 'POST' });
          setServerRun({ value, revision: qualityRevision });
        }, '六维质量体检已完成');
      }}><Activity size={16} aria-hidden="true" />{execute.pending ? '正在执行质量体检…' : '执行六维质量体检'}</Button>}
    </header>
    {!transfer || (!current && !canAccessGaps) ? <section className="panel empty-panel" role="status">
      {transfer ? '当前账号暂无体检与 Data Gap 权限。' : '请选择企业工作空间后进行数据体检。'}
    </section> : <>
      <dl className="quality-kpis" aria-label="质量与缺口概况">
        <div><dt>综合质量得分</dt><dd className="tabular">{run && inspected ? countText(run.overall_score) : '—'}</dd></div>
        <div><dt>跨表关联对齐率</dt><dd className="tabular">{run && aligned ? percent(run.alignment_rate) : '—'}</dd></div>
        <div><dt>已登记 Data Gap 数量</dt><dd className="tabular">{gapList.value ? countText(gapList.value.length) : '—'}</dd></div>
      </dl>
      {canViewQuality && <Panel title="六维合格率">
        {run ? <>
          {!inspected && <p className="muted">当前工作空间暂无可体检的落仓记录。</p>}
          <ul className="quality-dimensions">
            {run.dimensions.map((dimension) => <li key={dimension.code} className="quality-dimension">
              <div className="quality-dimension-heading">
                <h3>{dimension.name}</h3>
                <span className="tabular">{dimension.total_count ? percent(dimension.pass_rate) : '暂无检查项'}</span>
              </div>
              <progress max={100} value={dimension.pass_rate} aria-label={dimension.name}
                data-warning={dimension.issue_count > 0} />
              <p className="muted tabular">{countText(dimension.total_count)} 项检查 · {countText(dimension.issue_count)} 项异常</p>
            </li>)}
          </ul>
        </> : <p className="muted">{summaryHint}</p>}
      </Panel>}
      <Feedback {...execute.result} />
      {current && <>
        <div className="section-nav quality-tabs" aria-label="体检与核对" role="tablist" onKeyDown={switchTab}>
          {tabs.map((item) => <Button key={item.key} id={`${tabsId}-${item.key}`}
            role="tab" tabIndex={current.key === item.key ? 0 : -1} aria-selected={current.key === item.key}
            aria-controls={`${tabsId}-panel-${item.key}`} onClick={() => update('section', item.key)}>{item.label}</Button>)}
        </div>
        <div className="quality-tab-panel" role="tabpanel" id={`${tabsId}-panel-${current.key}`} aria-labelledby={`${tabsId}-${current.key}`}>
          {current.key === 'details' && <ResourceState state={runState}>
            {(value) => <Inspection key={value?.id} run={value} onRegister={gapPermissions.canWrite ? setIssue : undefined} />}
          </ResourceState>}
          {current.key === 'reconciliation' && <ReconciliationPanel api={api} transfer={transfer}
            runId={run?.id} canRead={canReadQuality} canConfirm={canConfirm} canExport={canExport} />}
          {current.key === 'remediation' && <RemediationPanel key={run?.id} api={api} transfer={transfer}
            runId={run?.id} signal={signal} canOpenSources={allows('read') || allows('upload') || allows('datasource:sync')} />}
        </div>
      </>}
      {canAccessGaps && <GapLedger api={api} transfer={transfer} ledger={{ ...gapList, value: search.get('gapStatus') === 'open'
        ? gapList.value?.filter((item) => item.status !== 'RESOLVED') : gapList.value }}
        refresh={() => setGapRevision((value) => value + 1)}
        issue={issue} clearIssue={() => setIssue(undefined)}
        onSupplemented={() => setQualityRevision((value) => value + 1)}
        qualityCheckPending={execute.pending} permissions={gapPermissions} />}
    </>}
  </div>;
}
