import { Activity } from 'lucide-react';
import { useCallback, useId, useMemo, useState, type KeyboardEvent } from 'react';
import { useLocation } from 'react-router-dom';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { useHistoryRecheck } from '../../history/use-history-recheck';
import { publishPermission, readinessPath, type Readiness, type RepairCode } from '../../mcp-services/api';
import type { Profile, Workspace } from '../../system/types';
import { createIngestionTransfer, type IngestionTransfer } from '../extract-and-load/api';
import { countText, gaps, gapTypes, percent, quality, type DataGap, type QualityIssue, type QualityRun } from './api';
import { GapLedger, type GapPermissions, type GapRepairFact } from './GapLedger';
import { Inspection } from './Inspection';
import { ReconciliationPanel } from './ReconciliationPanel';
import { RemediationPanel } from './RemediationPanel';

const time = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
const unavailable = '无法查看指定的数据缺口修复目标。';
const repairKeys = ['repairCode', 'gapId', 'repairRef'];

type RepairAddress = { code: RepairCode; workspaceId: number } & ({ id: number } | { ref: string });

function repairAddress(search: URLSearchParams, workspaceId: number, canRead: boolean, canReview: boolean): RepairAddress | undefined {
  const keys = ['section', 'gapStatus', 'workspace', ...repairKeys];
  if (keys.some((key) => search.getAll(key).length > 1) || search.get('section') !== 'gaps' ||
    search.get('gapStatus') !== 'open' || search.get('workspace') !== String(workspaceId)) return;
  const code = search.get('repairCode');
  if (!code || !Object.hasOwn(gapTypes, code) || search.has('gapId') === search.has('repairRef')) return;
  const id = search.get('gapId');
  if (id !== null) {
    if (!canRead || !/^[1-9]\d*$/.test(id) || Number(id) > 2_147_483_647) return;
    return { code: code as RepairCode, workspaceId, id: Number(id) };
  }
  const ref = search.get('repairRef');
  if (!canReview || code === 'custom' || !ref || !/^[A-Za-z0-9_-]{1,128}$/.test(ref)) return;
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

function RepairView({ api, address, transfer, permissions }: {
  api: Api; address: RepairAddress; transfer: IngestionTransfer; permissions: GapPermissions;
}) {
  // 每次精确落点都独立回读，不能借用发起页或另一个落点的查询结果。
  const read = useMemo<Api>(() => (path, options) => api(path, options), [api]);
  const [revision, setRevision] = useState(0);
  const [visible, setVisible] = useState(() => document.visibilityState !== 'hidden');
  const refresh = useCallback(() => {
    setVisible(true);
    setRevision((current) => current + 1);
  }, []);
  const hide = useCallback(() => setVisible(false), []);
  useHistoryRecheck(true, refresh, hide);

  const readiness = useResource<Readiness>(read, visible ? readinessPath : null, revision);
  const groups = visible && !readiness.error ? readiness.value?.repair_targets?.filter((group) => group.code === address.code) : undefined;
  const group = groups?.length === 1 ? groups[0] : undefined;
  const id = group && 'id' in address && group.gap_ids?.filter((value) => value === address.id).length === 1 ? address.id : undefined;
  const detail = useResource<DataGap & { workspace_id: number }>(read, id === undefined ? null : `${gaps}/${id}`, revision);
  const item = detail.error ? undefined : detail.value;
  const selected = item && item.id === id && item.workspace_id === address.workspaceId && item.gap_type === address.code &&
    (item.status === 'OPEN' || item.status === 'IN_PROGRESS') ? item : undefined;
  const fact = group && 'ref' in address ? findRepairFact(group, address.ref) : undefined;
  if (!visible || (!selected && !fact)) {
    const waiting = !visible || (!readiness.error && readiness.value === undefined) ||
      (id !== undefined && !detail.error && detail.value === undefined);
    return <Panel title="MCP 黄灯修复目标">
      <ResourceState state={{ error: waiting ? undefined : unavailable }}>{() => null}</ResourceState>
    </Panel>;
  }
  return <GapLedger api={api} transfer={transfer} ledger={{ value: selected ? [selected] : [] }}
    permissions={permissions} refresh={refresh} targeted repairFact={fact} />;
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
  const canReviewRepair = canReadGaps || canWriteGaps || canReadQuality;
  const address = useMemo(() => targeted && workspaceId !== undefined
    ? repairAddress(search, workspaceId, canReadGaps, canReviewRepair) : undefined,
  [search, targeted, workspaceId, canReadGaps, canReviewRepair]);
  const latest = useResource<QualityRun | null>(api, !targeted && transfer && canReadQuality ? `${quality}/checks/latest` : null, qualityRevision);
  const gapList = useResource<DataGap[]>(api, !targeted && transfer && gapPermissions.canRead ? gaps : null, gapRevision);

  if (targeted) {
    if (search.get('history.panel') === '1') return null;
    const canPublish = profile.is_fde_admin || profile.permissions.includes(publishPermission);
    const authority = JSON.stringify([location.key, workspaceId, profile.user_id, profile.is_fde_admin,
      profile.role_ids, profile.permissions, profile.data_scope, profile.dept_id, profile.dept_descendants]);
    return <div className="page-stack quality-page">
      <header className="quality-page-header"><h1>体检与 Data Gap</h1></header>
      {transfer && address && canPublish
        ? <RepairView key={authority} api={api} address={address} transfer={transfer} permissions={gapPermissions} />
        : <Feedback error={unavailable} />}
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
