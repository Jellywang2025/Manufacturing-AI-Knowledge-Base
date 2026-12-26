import { lazy, Suspense, useState } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { displayTime, scenes } from '../playbook/api';
import { reportsPath, type Report, type SavedReport, type ShareOptions } from './api';
import '../playbook/analysis.css';

const AnalysisResultView = lazy(() => import('../playbook/AnalysisResultView'));

export function ReportsPage({ api, transfer, download, available, canRead }: {
  api: Api; transfer: LibraryTransfer; download: (report: Report) => Promise<void>;
  available: boolean; canRead: boolean;
}) {
  return <div className="page-stack analysis-page">
    <header className="page-heading"><h1>分析报告库</h1></header>
    {!available ? <Feedback error="请先选择企业工作空间。" /> : !canRead
      ? <Feedback error="当前账号无分析报告查看权限。" /> :
      <ReportLibrary api={api} transfer={transfer} download={download} />}
  </div>;
}

function ReportLibrary({ api, transfer, download }: {
  api: Api; transfer: LibraryTransfer; download: (report: Report) => Promise<void>;
}) {
  const [selected, setSelected] = useState<number>();
  const [share, setShare] = useState(false);
  const [notice, setNotice] = useState<string>();
  const reports = useResource<Report[]>(api, reportsPath);
  const detail = useResource<SavedReport>(api, selected ? `${reportsPath}/${selected}` : null);
  const action = useMutation();
  const selection = reports.value?.find((report) => report.id === selected);

  return <>
    <Panel title="可查阅报告">
      <ResourceState state={reports}>{(items) => items.length ? <div className="analysis-report-list">
        {items.map((report) => <div key={report.id} className="analysis-report-row">
          <Button aria-pressed={selected === report.id} onClick={() => {
            setSelected(report.id); setShare(false); setNotice(undefined);
          }}>{report.title}</Button>
          <span>{scenes[report.scene]}</span><time dateTime={report.generated_at}>{displayTime(report.generated_at)}</time>
        </div>)}
      </div> : <p className="muted">暂无可查阅的报告。</p>}</ResourceState>
    </Panel>
    {selection && <>
      <div className="analysis-result-heading">
        <h2>{selection.title}</h2>
        <div className="analysis-actions">
          {selection.can_share && <Button onClick={() => setShare(true)}>分享</Button>}
          <Button disabled={action.pending} onClick={() => void action.run(() => download(selection), '报告已导出。')}>
            导出报告
          </Button>
        </div>
      </div>
      <Feedback {...action.result} message={notice || action.result.message} />
      <ResourceState state={detail}>{(report) => report.snapshot
        ? <Suspense fallback={<p role="status" className="muted">正在读取报告内容…</p>}>
          <AnalysisResultView key={report.id} result={report.snapshot} api={api} transfer={transfer} />
        </Suspense>
        : <Panel title="报告内容"><p className="muted">{report.data_notice}</p></Panel>
      }</ResourceState>
      {share && <ShareReport key={selection.id} api={api} report={selection} onClose={() => setShare(false)}
        onShared={() => { setShare(false); setNotice('报告已分享给所选对象。'); }} />}
    </>}
  </>;
}

function ShareReport({ api, report, onClose, onShared }: {
  api: Api; report: Report; onClose: () => void; onShared: () => void;
}) {
  const path = `${reportsPath}/${report.id}`;
  const options = useResource<ShareOptions>(api, `${path}/share-options`);
  const [users, setUsers] = useState<number[]>([]);
  const [departments, setDepartments] = useState<number[]>([]);
  const [risk, setRisk] = useState<string>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  function toggle(targets: number[], id: number) {
    return targets.includes(id) ? targets.filter((target) => target !== id) : [...targets, id];
  }

  async function submit(acknowledge: boolean) {
    setBusy(true);
    setError(undefined);
    try {
      await api(`${path}/share`, { method: 'POST', body: {
        user_ids: users, department_ids: departments, acknowledge_restricted: acknowledge,
      } });
      onShared();
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 409 && !acknowledge) setRisk(problem.message);
      else setError(errorMessage(problem));
    } finally {
      setBusy(false);
    }
  }

  if (!options.value) return <div className="analysis-actions">
    {options.error ? <Feedback error={options.error} /> : <p role="status">正在读取分享对象…</p>}
    <Button onClick={onClose}>关闭</Button>
  </div>;
  const choices = options.value;
  return <FormDrawer title={risk ? '确认分享风险' : '指定分享对象'} onDismiss={busy ? undefined : onClose}
    className="analysis-share">
    {risk ? <>
      <p className="analysis-risk" role="alert">{risk}</p>
      <p>所选对象可进入报告库，经营数据和原文按当前权限显示。</p>
    </> : <div className="analysis-share-options">
      <fieldset><legend>指定人员</legend>
        {choices.users.length === 0 && <p className="muted">暂无可选人员。</p>}
        {choices.users.map((user) => <label key={user.id}><input type="checkbox" disabled={busy}
          checked={users.includes(user.id)} onChange={() => setUsers(toggle(users, user.id))} />{user.name}</label>)}
      </fieldset>
      <fieldset><legend>指定部门</legend>
        {choices.departments.length === 0 && <p className="muted">暂无可选部门。</p>}
        {choices.departments.map((department) => <label key={department.id}><input type="checkbox" disabled={busy}
          checked={departments.includes(department.id)}
          onChange={() => setDepartments(toggle(departments, department.id))} />{department.name}</label>)}
      </fieldset>
    </div>}
    <Feedback error={error} />
    <div className="form-actions">
      {risk ? <Button onClick={() => setRisk(undefined)} disabled={busy}>返回修改</Button>
        : <Button data-drawer-dismiss disabled={busy}>取消</Button>}
      <Button variant={risk ? 'danger' : 'primary'} onClick={() => void submit(Boolean(risk))}
        disabled={busy || !(users.length || departments.length)}>{risk ? '确认分享' : '分享'}</Button>
    </div>
  </FormDrawer>;
}
