import { Activity } from 'lucide-react';
import { useId, useMemo, useState, type KeyboardEvent } from 'react';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { Profile, Workspace } from '../../system/types';
import { createIngestionTransfer } from '../extract-and-load/api';
import { countText, gaps, percent, quality, type DataGap, type QualityIssue, type QualityRun } from './api';
import { GapLedger } from './GapLedger';
import { Inspection } from './Inspection';
import { ReconciliationPanel } from './ReconciliationPanel';
import { RemediationPanel } from './RemediationPanel';

const time = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });

export function QualityAndGap({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const tabsId = useId();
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
  const gapPermissions = { canRead: allows('gap:read'), canWrite: allows('gap:write'), canUpload: allows('gap:upload') };
  const canAccessGaps = gapPermissions.canRead || gapPermissions.canWrite;
  const latest = useResource<QualityRun | null>(api, transfer && canReadQuality ? `${quality}/checks/latest` : null, qualityRevision);
  const gapList = useResource<DataGap[]>(api, transfer && gapPermissions.canRead ? gaps : null, gapRevision);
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
