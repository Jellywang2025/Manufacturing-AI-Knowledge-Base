import { Select } from 'antd';
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { ConfirmDialog, FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useMutation, usePagedResource, useResource } from '../../../lib/use-resource';
import { paths } from '../../../routes/registry';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { displayTime, scenes } from '../playbook/api';
import type { OriginalEvidenceLocation } from '../playbook/AnalysisResultView';
import { createReportDetailApi, projectionUnavailable, reportProjection, reportsPath,
  type PublishReport, type Report, type ReportReceipt, type SavedReport, type ShareOptions } from './api';
import { DocumentExport, type ExportFeedback, type ExportFormat } from './DocumentExport';
import '../playbook/analysis.css';

const AnalysisResultView = lazy(() => import('../playbook/AnalysisResultView'));
const formats = ['pdf', 'docx', 'xlsx', 'md', 'json'] as const;
const reportRecheckDelay = 15_000;
type ReportDownload = (report: Report, format: ExportFormat, signal?: AbortSignal, publish?: PublishReport) => Promise<void>;
type ReportOperation = (task: () => Promise<void>, completed: () => void, failed?: (error: unknown) => void) => Promise<void>;
type ReportRecheck = (requireFresh?: boolean) => Promise<ReportReceipt | false> | undefined;
type DetailCheck = { revision: number; result: Promise<ReportReceipt | false>; finish: (result: ReportReceipt | false) => void };
type ReportDenial = { message: string; order: number };
type ShareDraft = { users: number[]; departments: number[]; risk?: string };
const emptyShareDraft: ShareDraft = { users: [], departments: [] };

function denied(status?: number) {
  return status === 401 || status === 403 || status === 404;
}

export function ReportsPage({ api, transfer, download, available, canRead }: {
  api: Api; transfer: LibraryTransfer; download: ReportDownload;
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
  api: Api; transfer: LibraryTransfer; download: ReportDownload;
}) {
  const [search, setSearch] = useSearchParams();
  const location = useLocation();
  const activeLocation = useRef<typeof location | undefined>(undefined);
  const [detailRevision, setDetailRevision] = useState(0);
  const [listRevision, setListRevision] = useState(0);
  const [denials, setDenials] = useState(() => ({ api, records: new Map<string, ReportDenial>() }));
  const reportDenials = denials.api === api ? denials.records : undefined;
  const requestOrder = useRef(0);
  const historyPanel = search.get('history.panel') === '1';
  const [restored, setRestored] = useState(!historyPanel);
  const [windowVisible, setWindowVisible] = useState(!document.hidden);
  const currentPanel = !historyPanel && restored;
  const listPending = useRef(false);
  const detailCheck = useRef<DetailCheck | null>(null);
  const selected = search.get('report_id');
  const keyword = search.get('q')?.slice(0, 120) ?? '';
  const pageSize = [20, 50, 100].find((size) => size === Number(search.get('size'))) ?? 20;
  const pageNumber = Number(search.get('page'));
  const page = Number.isInteger(pageNumber) && pageNumber > 0 && pageNumber <= 20_000_000 ? pageNumber : 1;
  const scene = search.get('scene') ?? '';
  const reportId = selected !== null && /^[1-9]\d{0,9}$/.test(selected) && Number(selected) <= 2_147_483_647
    ? selected : null;
  // 每次进入报告作用域都创建新身份，返回同一报告不会接收旧写回执。
  const operationScope = useMemo(() => ({ api, reportId, currentPanel, pending: false }), [api, reportId, currentPanel]);
  const activeOperationScope = useRef<typeof operationScope | null>(null);
  const query = new URLSearchParams({ limit: String(pageSize), offset: String((page - 1) * pageSize) });
  if (keyword.trim()) query.set('q', keyword.trim());
  if (Object.hasOwn(scenes, scene)) query.set('status', scene);
  const listPath = currentPanel ? `${reportsPath}?${query}` : null;
  const listScope = useMemo(() => ({ api, path: listPath }), [api, listPath]);
  const activeListScope = useRef<typeof listScope | null>(null);
  useLayoutEffect(() => {
    activeListScope.current = listScope;
    return () => { activeListScope.current = null; };
  }, [listScope]);

  const listApi = useMemo<Api>(() => async <T,>(path: string, options?: Parameters<Api>[1]) => {
    const started = ++requestOrder.current;
    let total: number | undefined;
    const data = await api<T>(path, { ...options, headers: (headers) => {
      const header = headers.get('X-Total-Count');
      total = header === null ? undefined : Number(header);
      options?.headers?.(headers);
    } });
    if (activeListScope.current === listScope && path === listScope.path && !options?.signal?.aborted &&
        Array.isArray(data) && total !== undefined && Number.isSafeInteger(total) && total >= data.length &&
        data.every((item: Report) => item && Number.isSafeInteger(item.id) && item.id > 0)) {
      const returned = new Set(data.map((item: Report) => String(item.id)));
      if (returned.size !== data.length) return data;
      setDenials((previous) => {
        if (previous.api !== api || activeListScope.current !== listScope || options?.signal?.aborted) return previous;
        const records = new Map(previous.records);
        for (const [id, denial] of previous.records) {
          if (started > denial.order && returned.has(id)) records.delete(id);
        }
        return records.size === previous.records.size ? previous : { api, records };
      });
    }
    return data;
  }, [api, listScope]);
  const reports = usePagedResource<Report>(listApi, listPath, listRevision);
  const detailApi = useMemo(() => createReportDetailApi(api), [api]);
  const receipt = useResource<ReportReceipt>(detailApi, currentPanel && reportId ? `${reportsPath}/${reportId}` : null, detailRevision);
  const detail = { ...receipt, value: receipt.value?.report };
  const detailDenial = (denied(detail.errorStatus) ? detail.error : undefined)
    ?? (detail.value && String(detail.value.id) !== reportId ? '当前无法查看此报告。' : undefined);
  const reportDenial = reportId ? detailDenial ?? reportDenials?.get(reportId)?.message : undefined;

  const updateDenial = useCallback((id: string, message: string) => {
    const order = ++requestOrder.current;
    setDenials((previous) => {
      const records = previous.api === api ? new Map(previous.records) : new Map<string, ReportDenial>();
      records.set(id, { message, order });
      return { api, records };
    });
  }, [api]);

  useLayoutEffect(() => {
    if (reportId && detailDenial) updateDenial(reportId, detailDenial);
  }, [reportId, receipt.value, detailRevision, detailDenial, updateDenial]);

  function update(values: Record<string, string | null>) {
    const params = new URLSearchParams(search);
    for (const [key, value] of Object.entries(values)) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    setSearch(params, { replace: true });
  }

  useLayoutEffect(() => {
    activeLocation.current = location;
    return () => { activeLocation.current = undefined; };
  }, [location]);
  useLayoutEffect(() => { listPending.current = reports.pending; }, [reports.pending, listRevision]);
  useLayoutEffect(() => {
    activeOperationScope.current = operationScope;
    return () => { activeOperationScope.current = null; };
  }, [operationScope]);
  useLayoutEffect(() => () => {
    detailCheck.current?.finish(false);
    detailCheck.current = null;
  }, [api, reportId, currentPanel]);
  useLayoutEffect(() => {
    const check = detailCheck.current;
    if (!check || check.revision !== detailRevision || detail.pending) return;
    detailCheck.current = null;
    check.finish(receipt.value && !detail.error && !detailDenial && !denied(reports.errorStatus) ? receipt.value : false);
  }, [detailRevision, detail.pending, receipt.value, detail.error, detailDenial, reports.errorStatus]);
  useLayoutEffect(() => {
    if (historyPanel) {
      setRestored(false);
    } else if (!restored && windowVisible) {
      setDetailRevision((value) => value + 1);
      setListRevision((value) => value + 1);
      setRestored(true);
    }
  }, [historyPanel, restored, windowVisible]);

  const operate = useCallback<ReportOperation>(async (task, completed, failed) => {
    if (activeOperationScope.current !== operationScope || !operationScope.currentPanel ||
      !operationScope.reportId || operationScope.pending) return;
    operationScope.pending = true;
    try {
      await task();
    } catch (error) {
      if (activeOperationScope.current !== operationScope) return;
      if (error instanceof ApiError && denied(error.status)) updateDenial(operationScope.reportId, error.message);
      if (!failed) throw error;
      failed(error);
      return;
    } finally {
      operationScope.pending = false;
    }
    if (activeOperationScope.current === operationScope) completed();
  }, [operationScope, updateDenial]);
  const recheckDetail = useCallback<ReportRecheck>((requireFresh = false) => {
    if (document.hidden || !currentPanel || !reportId || activeOperationScope.current !== operationScope) return;
    if (detailCheck.current) return requireFresh ? undefined : detailCheck.current.result;
    if (detail.pending || operationScope.pending) return;
    let finish!: DetailCheck['finish'];
    const result = new Promise<ReportReceipt | false>((resolve) => { finish = resolve; });
    const revision = detailRevision + 1;
    detailCheck.current = { revision, result, finish };
    setDetailRevision(revision);
    return result;
  }, [currentPanel, reportId, detail.pending, detailRevision, operationScope]);
  const inFlightRecheck = useCallback<ReportRecheck>(() => detailCheck.current?.result, []);
  const recheck = useCallback(() => {
    if (document.hidden || !currentPanel || activeOperationScope.current !== operationScope || operationScope.pending) return;
    if (!listPending.current) {
      listPending.current = true;
      setListRevision((value) => value + 1);
    }
    void recheckDetail();
  }, [currentPanel, operationScope, recheckDetail]);
  useEffect(() => {
    function onVisibility() {
      setWindowVisible(!document.hidden);
      recheck();
    }
    window.addEventListener('focus', onVisibility);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('focus', onVisibility);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [recheck]);
  useEffect(() => {
    if (!currentPanel || !windowVisible) return;
    let timer: number;
    const schedule = () => {
      timer = window.setTimeout(() => {
        recheck();
        if (!document.hidden) schedule();
      }, reportRecheckDelay);
    };
    schedule();
    return () => window.clearTimeout(timer);
  }, [currentPanel, windowVisible, recheck]);

  return <>
    {currentPanel && <Panel title="可查阅报告">
      <Feedback error={reports.error} />
      <BusinessTable id="reports" rowKey="id" rows={reports.error ? [] : (reports.value?.items ?? []).filter(({ id }) =>
        !reportDenials?.has(String(id)) && !(String(id) === reportId && detailDenial))}
        loading={reports.pending} empty="暂无可查阅的报告" onRefresh={() => { recheck(); }}
        toolbar={[<Select key="scene" aria-label="分析场景" value={scene || undefined} allowClear placeholder="分析场景"
          options={Object.entries(scenes).map(([value, label]) => ({ value, label }))}
          onChange={(value) => update({ scene: value ?? null, page: null })} />]}
        remote={{ total: reports.value?.total ?? 0, page, size: pageSize, keyword,
          onKeyword: (q) => update({ q, page: null }),
          onPage: (next, size) => update({ page: String(next), size: String(size) }) }}
        columns={[
          { title: '报告名称', dataIndex: 'title', render: (_, item) =>
            <Button aria-pressed={reportId === String(item.id)} onClick={() => update({ report_id: String(item.id) })}>{item.title}</Button> },
          { title: '分析场景', dataIndex: 'scene', render: (_, item) => scenes[item.scene] },
          { title: '生成时间', dataIndex: 'generated_at', render: (_, item) => displayTime(item.generated_at) },
        ]} />
      {reports.value?.total === 0 && !keyword && !scene && <Link to={paths.playbook}>前往场景分析</Link>}
    </Panel>}
    {currentPanel && selected !== null && !reportId && <Feedback error="当前无法查看此报告。" />}
    {reportId && <ReportDetail key={reportId} api={api} reportId={reportId} transfer={transfer} download={download}
      recheck={recheckDetail} inFlightRecheck={inFlightRecheck}
      detail={detail} marker={receipt.value?.marker ?? null} visible={currentPanel} operate={operate} denial={denied(reports.errorStatus) ? reports.error : reportDenial}
      onDenied={(message) => updateDenial(reportId, message)}
      close={() => update({ report_id: null })} deleted={() => {
        const current = activeLocation.current;
        if (!current || new URLSearchParams(current.search).get('history.panel') === '1') return;
        if (current === location) update({ report_id: null });
        else if (new URLSearchParams(current.search).get('report_id') === reportId) {
          setDetailRevision((value) => value + 1);
        }
        setListRevision((value) => value + 1);
      }} />}
  </>;
}

function ReportDetail({ api, reportId, transfer, download, detail, marker, visible, operate, recheck, inFlightRecheck, denial, onDenied, close, deleted }: {
  api: Api; reportId: string; transfer: LibraryTransfer; download: ReportDownload;
  detail: ReturnType<typeof useResource<SavedReport>>; marker: string | null; visible: boolean; operate: ReportOperation;
  recheck: ReportRecheck; inFlightRecheck: ReportRecheck; denial?: string;
  onDenied: (message: string) => void;
  close: () => void; deleted: () => void;
}) {
  const [share, setShare] = useState<'choose' | 'view'>();
  const [draft, setDraft] = useState(emptyShareDraft);
  const [notice, setNotice] = useState<string>();
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [originalLocation, setOriginalLocation] = useState<OriginalEvidenceLocation>();
  const location = useLocation();
  const exportRequest = useRef<AbortController | undefined>(undefined);
  const exportAuthority = useRef<{ generation: number; projection?: string; marker?: string | null }>({ generation: 0 });
  const latestRecheck = useRef(recheck);
  const [exportFeedback, setExportFeedback] = useState<ExportFeedback>({});
  const path = `${reportsPath}/${reportId}`;
  const action = useMutation();
  const selection = denial || detail.error ? undefined : detail.value;
  const detailError = denial ?? detail.error;
  const invalidateExport = useCallback(() => {
    exportAuthority.current = { generation: exportAuthority.current.generation + 1 };
    exportRequest.current?.abort();
    exportRequest.current = undefined;
  }, []);
  useLayoutEffect(() => {
    setExportFeedback({});
    function onVisibility() {
      if (!document.hidden) return;
      invalidateExport();
      setExportFeedback({});
    }
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      invalidateExport();
    };
  }, [api, download, location, visible, invalidateExport]);
  useLayoutEffect(() => {
    latestRecheck.current = recheck;
  }, [recheck]);
  useLayoutEffect(() => {
    if (detailError || !visible) {
      invalidateExport();
      setExportFeedback({});
    } else if (selection) {
      const projection = reportProjection(selection);
      if (exportAuthority.current.projection !== undefined && (exportAuthority.current.projection !== projection ||
          exportAuthority.current.marker !== marker)) {
        invalidateExport();
        setExportFeedback({});
      }
      exportAuthority.current.projection = projection;
      exportAuthority.current.marker = marker;
    }
  }, [detailError, visible, selection, marker, api, download, location, invalidateExport]);
  useLayoutEffect(() => {
    setOriginalLocation(undefined);
  }, [api, transfer]);
  useLayoutEffect(() => {
    if (denial || (detail.value && !detail.value.snapshot)) setOriginalLocation(undefined);
  }, [denial, detail.value]);
  const clearShare = useCallback(() => {
    setShare(undefined);
    setDraft(emptyShareDraft);
  }, []);
  useEffect(() => {
    if (denial || detail.value?.can_share === false) {
      clearShare();
      setConfirmDelete(false);
      setNotice(undefined);
    }
  }, [denial, detail.value?.can_share, clearShare]);

  async function exportReport(report: SavedReport, format: ExportFormat, success: string) {
    const { generation, projection, marker: initialMarker } = exportAuthority.current;
    if (document.hidden || exportRequest.current || projection === undefined || projection !== reportProjection(report)) return;
    if (!initialMarker) {
      setExportFeedback({ error: projectionUnavailable });
      return;
    }
    const controller = new AbortController();
    exportRequest.current = controller;
    setExportFeedback({ pending: true });
    const current = () => !document.hidden && !controller.signal.aborted && exportRequest.current === controller &&
      exportAuthority.current.generation === generation && exportAuthority.current.projection === projection &&
      exportAuthority.current.marker === initialMarker;
    let delivered = false;
    try {
      await download(report, format, controller.signal, async (deliver, fileMarker) => {
        // 在途结果可提前拦截，只有文件完整之后发起的新读取可授权交付。
        if (!current() || delivered) return;
        if (fileMarker !== initialMarker) throw new ApiError(409, projectionUnavailable);
        let pending = inFlightRecheck();
        while (current() && pending) {
          if (!await pending) break;
          pending = inFlightRecheck();
        }
        if (current() && !pending) {
          const publication = latestRecheck.current(true);
          const fresh = await publication;
          if (fresh && fresh.marker === initialMarker && reportProjection(fresh.report) === projection &&
              current() && !inFlightRecheck()) {
            deliver();
            delivered = true;
            return;
          }
        }
        if (current()) {
          invalidateExport();
          setExportFeedback({});
        }
      });
      if (current()) setExportFeedback(delivered ? { message: success } : {});
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiError && denied(error.status)) {
        invalidateExport();
        setExportFeedback({});
        onDenied(error.message);
      } else setExportFeedback({ error: errorMessage(error) });
    } finally {
      if (exportRequest.current === controller) exportRequest.current = undefined;
    }
  }

  if (!visible) return null;
  return <WorkbenchDrawer title={<span role="heading" aria-level={2}>{selection?.title ?? '报告详情'}</span>}
    size="compare" onDismiss={close}>
    <ResourceState state={{ value: selection, error: detailError }}>{(report) => <>
        <div className="analysis-actions">
          {report.can_share && <>
            <Button onClick={() => setShare('choose')}>分享</Button>
            <Button onClick={() => setShare('view')}>已分享给谁</Button>
            <Button variant="danger" onClick={() => setConfirmDelete(true)}>删除报告</Button>
          </>}
          <DocumentExport formats={formats} label="导出报告" controlled={{ ...exportFeedback,
            run: (format, message) => exportReport(report, format, message) }} />
        </div>
      <Feedback message={notice} />
      {report.snapshot
        ? <Suspense fallback={<p role="status" className="muted">正在读取报告内容…</p>}>
          <AnalysisResultView key={report.id} result={report.snapshot} api={api} transfer={transfer}
            originalLocation={{ value: originalLocation, onChange: setOriginalLocation }} />
        </Suspense>
        : <Panel title="报告内容"><p className="muted">{report.data_notice}</p></Panel>
      }
      {report.can_share && share === 'choose' && <ShareReport api={api} report={report} draft={draft}
        setDraft={setDraft} operate={operate} onAccessLost={onDenied} onClose={clearShare}
        onShared={() => { clearShare(); setNotice('报告已分享给所选对象。'); }} />}
      {report.can_share && share === 'view' && <ReportRecipients api={api} path={path} operate={operate}
        onAccessLost={onDenied} close={clearShare} />}
      {report.can_share && confirmDelete && <ConfirmDialog title="删除报告" onDismiss={action.pending ? undefined : () => setConfirmDelete(false)}>
        <p>删除后，你和已分享对象都无法再打开此报告。</p>
        <Feedback error={action.result.error} />
        <div className="form-actions">
          <Button disabled={action.pending} onClick={() => setConfirmDelete(false)}>取消</Button>
          <Button variant="danger" disabled={action.pending} onClick={() => void action.run(async () => {
            await operate(async () => {
              await api(`${path}?confirm=true`, { method: 'DELETE' });
            }, deleted);
          }, '')}>确认删除</Button>
        </div>
      </ConfirmDialog>}
    </>}</ResourceState>
  </WorkbenchDrawer>;
}

function ReportRecipients({ api, path, operate, onAccessLost, close }: {
  api: Api; path: string; operate: ReportOperation; onAccessLost: (message: string) => void; close: () => void;
}) {
  const action = useMutation();
  const [confirm, setConfirm] = useState(false);
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState<string>();
  const recipients = useResource<ShareOptions>(api, `${path}/shares`, revision);
  useEffect(() => {
    if (recipients.error && denied(recipients.errorStatus)) onAccessLost(recipients.error);
  }, [recipients.error, recipients.errorStatus, onAccessLost]);
  return <WorkbenchDrawer title="已分享给谁" size="form" onDismiss={close}>
    <Feedback message={notice} />
    <ResourceState state={recipients}>{(items) => items.users.length || items.departments.length ? <>
      {items.users.length > 0 && <section><h3>人员</h3><ul>{items.users.map((user) => <li key={user.id}>{user.name}</li>)}</ul></section>}
      {items.departments.length > 0 && <section><h3>部门</h3><ul>{items.departments.map((dept) => <li key={dept.id}>{dept.name}</li>)}</ul></section>}
      <Button variant="danger" disabled={action.pending} onClick={() => setConfirm(true)}>撤回分享</Button>
    </> : <p>暂无分享对象</p>}</ResourceState>
    {confirm && <ConfirmDialog title="撤回分享" onDismiss={action.pending ? undefined : () => setConfirm(false)}>
      <p>撤回后，所有已分享对象将失去此报告的查阅权限。</p>
      <Feedback error={action.result.error} />
      <div className="form-actions">
        <Button disabled={action.pending} onClick={() => setConfirm(false)}>取消</Button>
        <Button variant="danger" disabled={action.pending} onClick={() => void action.run(async () => {
          await operate(async () => { await api(`${path}/shares?confirm=true`, { method: 'DELETE' }); }, () => {
            setConfirm(false);
            setRevision((value) => value + 1);
            setNotice('分享已撤回。');
          });
        }, '')}>确认撤回</Button>
      </div>
    </ConfirmDialog>}
  </WorkbenchDrawer>;
}

function ShareReport({ api, report, draft, setDraft, operate, onAccessLost, onClose, onShared }: {
  api: Api; report: Report; draft: ShareDraft; setDraft: (draft: ShareDraft) => void;
  operate: ReportOperation; onAccessLost: (message: string) => void; onClose: () => void; onShared: () => void;
}) {
  const path = `${reportsPath}/${report.id}`;
  const options = useResource<ShareOptions>(api, `${path}/share-options`);
  const { users, departments, risk } = draft;
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (options.error && denied(options.errorStatus)) onAccessLost(options.error);
  }, [options.error, options.errorStatus, onAccessLost]);

  function toggle(targets: number[], id: number) {
    return targets.includes(id) ? targets.filter((target) => target !== id) : [...targets, id];
  }

  async function submit(acknowledge: boolean) {
    setBusy(true);
    setError(undefined);
    try {
      await operate(async () => { await api(`${path}/share`, { method: 'POST', body: {
        user_ids: users, department_ids: departments, acknowledge_restricted: acknowledge,
      } }); }, onShared, (problem) => {
        if (problem instanceof ApiError && problem.status === 409 && !acknowledge) setDraft({ ...draft, risk: problem.message });
        else setError(errorMessage(problem));
      });
    } finally {
      setBusy(false);
    }
  }

  const title = risk ? '确认分享风险' : '指定分享对象';
  return <FormDrawer title={<span role="heading" aria-level={2}>{title}</span>} onDismiss={busy ? undefined : onClose}
    dirty={Boolean(users.length || departments.length)} className="analysis-share">
    <ResourceState state={options}>{(choices) => <>{risk ? <>
      <p className="analysis-risk" role="alert">{risk}</p>
      <p>所选对象可进入报告库，经营数据和原文按当前权限显示。</p>
    </> : <div className="analysis-share-options">
      <fieldset><legend>指定人员</legend>
        {choices.users.length === 0 && <p className="muted">暂无可选人员。</p>}
        {choices.users.map((user) => <label key={user.id}><input type="checkbox" disabled={busy}
          checked={users.includes(user.id)} onChange={() => setDraft({ ...draft, users: toggle(users, user.id) })} />{user.name}</label>)}
      </fieldset>
      <fieldset><legend>指定部门</legend>
        {choices.departments.length === 0 && <p className="muted">暂无可选部门。</p>}
        {choices.departments.map((department) => <label key={department.id}><input type="checkbox" disabled={busy}
          checked={departments.includes(department.id)}
          onChange={() => setDraft({ ...draft, departments: toggle(departments, department.id) })} />{department.name}</label>)}
      </fieldset>
    </div>}
    <Feedback error={error} />
    <div className="form-actions">
      {risk ? <Button onClick={() => setDraft({ ...draft, risk: undefined })} disabled={busy}>返回修改</Button>
        : <Button data-drawer-dismiss disabled={busy}>取消</Button>}
      <Button variant={risk ? 'danger' : 'primary'} onClick={() => void submit(Boolean(risk))}
        disabled={busy || !(users.length || departments.length)}>{risk ? '确认分享' : '分享'}</Button>
    </div>
    </>}</ResourceState>
  </FormDrawer>;
}
