import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../../components/Controls';
import { EmptyJourney, NextStepLink, type NextStep } from '../../../components/empty/EmptyJourney';
import { ApiError, errorMessage, scopedSignal, type Api } from '../../../lib/api';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { paths } from '../../../routes/registry';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { reportsPath, type Report } from '../reports/api';
import { scenes, todayInChina, type AnalysisRun, type Scene } from './api';
import { scopedBusinessLink, verifyContractAnalysis, type AnalysisTarget, type ContractFact } from './analysis-target';
import './analysis.css';

const AnalysisResultView = lazy(() => import('./AnalysisResultView'));

type Props = {
  api: Api; signal?: AbortSignal; transfer: LibraryTransfer; available: boolean; canRead: boolean;
  canReadReceivables: boolean; canSave: boolean; authorityKey?: string;
  workspaceId?: number; isFde?: boolean; canVerifyContracts?: boolean;
  configure?: { mapping?: NextStep; ruling?: NextStep; sources?: NextStep };
};

function nextStep(problem: unknown, actions: Props['configure']) {
  if (!(problem instanceof ApiError) || problem.status !== 409) return undefined;
  if (problem.message === '请先完成经营台账映射并确认生效口径') return actions?.mapping;
  if (problem.message === '所选业务日没有生效指标口径，请先确认口径') return actions?.ruling;
  return undefined;
}

export function PlaybookPage(props: Props) {
  const [search] = useOptionalSearch();
  const order = search.get('sales_order_no');
  const contract = search.get('contract_no');
  const workspace = search.get('workspace');
  const wrongWorkspace = workspace !== null && workspace !== String(props.workspaceId ?? '');
  const missingWorkspace = props.isFde && workspace === null && Boolean(order || contract);
  const denied = Boolean(contract && !props.canReadReceivables);
  const target: AnalysisTarget | undefined = order && !contract ? { kind: 'order', number: order }
    : contract && !order && !denied ? { kind: 'contract', number: contract, recordId: search.get('record_id') } : undefined;
  return <div className="page-stack analysis-page">
    <header className="page-heading"><h1>OTC 场景分析</h1></header>
    {wrongWorkspace ? <Feedback error="无法访问链接指定的企业工作空间" />
      : missingWorkspace ? <Feedback error="链接缺少企业工作空间，请从经营单据重新进入。" />
      : !props.available ? <Feedback error="请先选择企业工作空间。" /> : !props.canRead
      ? <Feedback error="当前账号无场景分析查看权限。" /> : <>
        {denied && <Feedback error="当前范围无法查看指定回款场景。" />}
        <AnalysisSession key={JSON.stringify([target, props.canReadReceivables, props.authorityKey])} {...props} target={target} />
      </>}
  </div>;
}

function AnalysisSession({ api, signal, transfer, canReadReceivables, canSave, workspaceId, canVerifyContracts, configure, target }: Props & {
  target?: AnalysisTarget;
}) {
  const [scene, setScene] = useState<Scene>(target?.kind === 'contract' ? 'receivables' : 'fulfillment');
  const [date, setDate] = useState(todayInChina);
  const [analysis, setAnalysis] = useState<{ result: AnalysisRun; contract?: ContractFact }>();
  const result = analysis?.result;
  const [error, setError] = useState<{ message: string; action?: NextStep }>();
  const [busy, setBusy] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saved, setSaved] = useState<number>();
  const request = useRef<AbortController>(null);
  const scopedTarget = target && (target.kind === 'contract') === (scene === 'receivables') ? target : undefined;
  useEffect(() => () => request.current?.abort(), [api, signal]);

  function clearResult() {
    setAnalysis(undefined);
    setSaved(undefined);
    setSaveOpen(false);
    setError(undefined);
  }

  async function analyze() {
    if (request.current) return;
    clearResult();
    const controller = new AbortController();
    request.current = controller;
    const currentSignal = scopedSignal(signal, controller.signal);
    setBusy(true);
    try {
      const run = await api<AnalysisRun>('/analysis/otc/runs', {
        method: 'POST', body: { scene, business_date: date }, signal: currentSignal,
      });
      const nextAnalysis = scopedTarget?.kind === 'contract'
        ? await verifyContractAnalysis(run, scopedTarget, api, Boolean(canVerifyContracts), currentSignal) : { result: run };
      currentSignal.throwIfAborted();
      setAnalysis(nextAnalysis);
    } catch (problem) {
      if (!currentSignal.aborted) setError({ message: errorMessage(problem), action: nextStep(problem, configure) });
    } finally {
      if (request.current === controller) request.current = null;
      if (!currentSignal.aborted) setBusy(false);
    }
  }

  return <>
    <form className="panel analysis-form" onSubmit={(event) => { event.preventDefault(); void analyze(); }}>
      <Field label="分析场景">
        <select value={scene} onChange={(event) => { clearResult(); setScene(event.target.value as Scene); }} disabled={busy}>
          <option value="fulfillment">{scenes.fulfillment}</option>
          {canReadReceivables && <option value="receivables">{scenes.receivables}</option>}
        </select>
      </Field>
      <Field label="业务日期"><input required type="date" value={date} max={todayInChina()}
        onChange={(event) => { clearResult(); setDate(event.target.value); }} disabled={busy} /></Field>
      <Button variant="primary" type="submit" disabled={busy}>运行分析</Button>
      {scopedTarget && <p className="analysis-focus">待核对{scopedTarget.kind === 'order' ? '订单' : '合同'} {scopedTarget.number}</p>}
    </form>
    <Feedback error={error?.message} message={canSave && saved ? '已保存至分析报告库。' : undefined} />
    {error?.action && <NextStepLink action={error.action} />}
    {canSave && saved && <NextStepLink action={{
      to: scopedBusinessLink(paths.reports, new URLSearchParams({ report_id: String(saved) }), workspaceId),
      label: '前往报告库查看/分享',
    }} />}
    {busy && <p role="status" className="muted">正在核对经营数据与依据…</p>}
    {result && <>
      <div className="analysis-result-heading"><h2>{scenes[result.scene]}</h2>
        {canSave && <Button onClick={() => setSaveOpen(true)}>保存报告</Button>}
      </div>
      {result.rows.length === 0 && configure?.sources && <EmptyJourney
        description="当前日期和权限范围内没有可核对的单据。" action={configure.sources} />}
      <Suspense fallback={<p role="status" className="muted">正在准备分析结果…</p>}>
        <AnalysisResultView key={result.analysis_id} result={result} api={api} transfer={transfer}
          target={scopedTarget} contract={analysis?.contract} />
      </Suspense>
    </>}
    {result && canSave && saveOpen && <SaveReport api={api} signal={signal} result={result} onClose={() => setSaveOpen(false)}
      onSaved={(id) => { setSaveOpen(false); setSaved(id); }} />}
  </>;
}

function SaveReport({ api, signal, result, onClose, onSaved }: {
  api: Api; signal?: AbortSignal; result: AnalysisRun; onClose: () => void; onSaved: (id: number) => void;
}) {
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const request = useRef<AbortController>(null);
  useEffect(() => () => request.current?.abort(), [api, signal]);
  async function save() {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    const currentSignal = scopedSignal(signal, controller.signal);
    setBusy(true);
    setError(undefined);
    try {
      const report = await api<Report>(reportsPath, { method: 'POST', signal: currentSignal,
        body: { analysis_id: result.analysis_id, title: title.trim() || scenes[result.scene] } });
      currentSignal.throwIfAborted();
      onSaved(report.id);
    } catch (problem) {
      if (!currentSignal.aborted) setError(errorMessage(problem));
    } finally {
      request.current = null;
      if (!currentSignal.aborted) setBusy(false);
    }
  }
  return <FormDrawer title="保存分析报告" onDismiss={busy ? undefined : onClose}>
    <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
      <Field label="报告名称"><input autoFocus maxLength={160} value={title} placeholder={scenes[result.scene]}
        onChange={(event) => setTitle(event.target.value)} disabled={busy} /></Field>
      <p className="muted">报告将保存本次分析的事实、口径和依据，默认仅本人可查阅。</p>
      <Feedback error={error} />
      <div className="form-actions"><Button data-drawer-dismiss onClick={onClose} disabled={busy}>取消</Button>
        <Button variant="primary" type="submit" disabled={busy}>保存</Button></div>
    </form>
  </FormDrawer>;
}
