import { lazy, Suspense, useState } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../../components/Controls';
import { errorMessage, type Api } from '../../../lib/api';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { scenes, todayInChina, type AnalysisRun, type Scene } from './api';
import './analysis.css';

const AnalysisResultView = lazy(() => import('./AnalysisResultView'));

export function PlaybookPage({ api, transfer, available, canRead, canReadReceivables, canSave }: {
  api: Api; transfer: LibraryTransfer; available: boolean; canRead: boolean;
  canReadReceivables: boolean; canSave: boolean;
}) {
  const [scene, setScene] = useState<Scene>('fulfillment');
  const [date, setDate] = useState(todayInChina);
  const [result, setResult] = useState<AnalysisRun>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saved, setSaved] = useState(false);

  async function analyze() {
    setBusy(true);
    setError(undefined);
    setResult(undefined);
    setSaved(false);
    try {
      setResult(await api<AnalysisRun>('/analysis/otc/runs', {
        method: 'POST', body: { scene, business_date: date },
      }));
    } catch (problem) {
      setError(errorMessage(problem));
    } finally {
      setBusy(false);
    }
  }

  return <div className="page-stack analysis-page">
    <header className="page-heading"><h1>OTC 场景分析</h1></header>
    {!available ? <Feedback error="请先选择企业工作空间。" /> : !canRead
      ? <Feedback error="当前账号无场景分析查看权限。" /> : <>
        <form className="panel analysis-form" onSubmit={(event) => { event.preventDefault(); void analyze(); }}>
          <Field label="分析场景">
            <select value={scene} onChange={(event) => setScene(event.target.value as Scene)} disabled={busy}>
              <option value="fulfillment">{scenes.fulfillment}</option>
              {canReadReceivables && <option value="receivables">{scenes.receivables}</option>}
            </select>
          </Field>
          <Field label="业务日期"><input required type="date" value={date} max={todayInChina()}
            onChange={(event) => setDate(event.target.value)} disabled={busy} /></Field>
          <Button variant="primary" type="submit" disabled={busy}>运行分析</Button>
        </form>
        <Feedback error={error} message={saved ? '已保存至分析报告库。' : undefined} />
        {busy && <p role="status" className="muted">正在核对经营数据与依据…</p>}
        {result && <>
          <div className="analysis-result-heading"><h2>{scenes[result.scene]}</h2>
            {canSave && <Button onClick={() => setSaveOpen(true)}>保存报告</Button>}
          </div>
          <Suspense fallback={<p role="status" className="muted">正在准备分析结果…</p>}>
            <AnalysisResultView key={result.analysis_id} result={result} api={api} transfer={transfer} />
          </Suspense>
        </>}
        {result && saveOpen && <SaveReport api={api} result={result} onClose={() => setSaveOpen(false)}
          onSaved={() => { setSaveOpen(false); setSaved(true); }} />}
      </>}
  </div>;
}

function SaveReport({ api, result, onClose, onSaved }: {
  api: Api; result: AnalysisRun; onClose: () => void; onSaved: () => void;
}) {
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  async function save() {
    setBusy(true);
    setError(undefined);
    try {
      await api('/analysis/reports', { method: 'POST',
        body: { analysis_id: result.analysis_id, title: title.trim() || scenes[result.scene] } });
      onSaved();
    } catch (problem) {
      setError(errorMessage(problem));
    } finally {
      setBusy(false);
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
