import { lazy, Suspense, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { Button, Feedback, Field, Panel } from '../../../components/Controls';
import { FormDrawer, WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import type { LibraryTransfer } from '../library/api';
import { OriginalPage } from '../review/OriginalPage';
import { GuidePrompts } from './GuidePrompts';
import { SavedExplorations } from './SavedExplorations';
import {
  assetsPath, exploration, post, workspaceUrl, type Ask, type Asset, type Evidence, type Plan, type Receipt, type Result,
} from './exploration-api';

const Waterfall = lazy(() => import('./ExplorationWaterfall'));

const metricNames: Record<string, string> = {
  overdue_receivables: '已确认逾期未收', paid_amount: '已收金额', outstanding_amount: '未收金额',
  order_quantity: '下单量', delivered_quantity: '已交付量', unshipped_quantity: '待发量',
  margin: '毛利', margin_rate: '毛利率', missing_count: '缺依据订单', margin_change: '毛利变动',
  revenue: '有效收入', valid_count: '可核算订单',
};

export function Exploration({ api, transfer, space, workspace, canUseGuides, canSave, canRegisterGap }: {
  api: Api; transfer: LibraryTransfer; space?: number; workspace?: number;
  canUseGuides: boolean; canSave: boolean; canRegisterGap: boolean;
}) {
  const [question, setQuestion] = useState('');
  const [prepared, setPrepared] = useState<{ ask: Ask; plan: Plan }>();
  const [result, setResult] = useState<Result>();
  const [previous, setPrevious] = useState<{ question: string; answer: string }[]>([]);
  const [receipt, setReceipt] = useState<Receipt>();
  const [citation, setCitation] = useState<Evidence>();
  const [error, setError] = useState('');
  const [loading, setLoading] = useState('');
  const [saveKind, setSaveKind] = useState<Asset['kind']>();
  const [saved, setSaved] = useState<{ kind: Asset['kind']; guide: number | null }>();
  const [showAssets, setShowAssets] = useState(false);
  const [revision, setRevision] = useState(0);
  const request = useRef<AbortController>(null);

  useEffect(() => () => request.current?.abort(), []);

  async function act(label: string, operation: (signal: AbortSignal) => Promise<void>) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setError('');
    setLoading(label);
    try {
      await operation(controller.signal);
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
        setResult(undefined);
        setPrevious([]);
        setCitation(undefined);
        setPrepared(undefined);
      }
      setError(errorMessage(cause));
    } finally {
      if (!controller.signal.aborted) setLoading('');
    }
  }

  function planQuestion(event: FormEvent) {
    event.preventDefault();
    const text = question.trim();
    if (!text) return;
    const ask = { question: text, space_id: space, follow_up: result?.follow_up ?? undefined };
    if (prepared && result) {
      const last = { question: prepared.ask.question, answer: result.answer };
      setPrevious((rows) => [...rows.slice(-19), last]);
    }
    setResult(undefined);
    setPrepared(undefined);
    setReceipt(undefined);
    setSaved(undefined);
    void act('正在核对可用工具和查证范围…', async (signal) => {
      const plan = await post<Plan>(api, exploration + '/plan', ask, signal);
      setPrepared({ ask, plan });
    });
  }

  function run() {
    if (!prepared) return;
    const { ask, plan } = prepared;
    void act('正在读取授权数据和原文…', async (signal) => {
      const value = await post<Result>(api, exploration + '/query', {
        ...ask, follow_up: plan.follow_up ?? ask.follow_up,
      }, signal);
      setResult(value);
      setQuestion('');
    });
  }

  return <>
    <Panel title="经营查证">
      {canUseGuides && <GuidePrompts api={api} insert={(text) => setQuestion((old) => old ? old + '\n' + text : text)} />}
      <form className="form-stack" onSubmit={planQuestion}>
        <Field label="问题"><textarea rows={3} required maxLength={2000} value={question}
          placeholder="例如，华东上月毛利为什么下滑？关联的合同怎么约定？"
          onChange={(event) => setQuestion(event.target.value)} /></Field>
        <div className="knowledge-actions">
          <Button type="submit" variant="primary" disabled={!question.trim() || Boolean(loading)}>查看查证计划</Button>
          {result && <Button onClick={() => {
            setResult(undefined); setPrepared(undefined); setReceipt(undefined); setSaved(undefined); setPrevious([]);
          }}>开始新对话</Button>}
          {canSave && <Button aria-expanded={showAssets} onClick={() => setShowAssets((value) => !value)}>已保存路径</Button>}
        </div>
      </form>
    </Panel>
    {loading && <p role="status" aria-live="polite">{loading}</p>}
    {error && <Feedback error={error} />}
    {previous.length > 0 && <details>
      <summary>本次对话记录</summary>
      <ol>{previous.map((turn, index) => <li key={index}>
        <strong>{turn.question}</strong><p>{turn.answer}</p>
      </li>)}</ol>
    </details>}
    {prepared && <Panel title="查证计划">
      <p>{prepared.ask.question}</p>
      {prepared.plan.plan.length > 0 && <ol>{prepared.plan.plan.map((item) => <li key={item.tool}>{item.label}</li>)}</ol>}
      {prepared.plan.limitations.map((item) => <p key={item} className="muted">{item}</p>)}
      {!result && <Button variant="primary" disabled={Boolean(loading)} onClick={run}>开始查证</Button>}
    </Panel>}
    {result && <ExplorationResult result={result} workspace={workspace} canRegisterGap={canRegisterGap}
      openCitation={setCitation}>
      {result.draft && <section className="exploration-stop" aria-label="STOP 提案草稿">
        <h3>STOP 提案草稿</h3>
        <p>{result.draft.order_no} · {result.draft.action === 'pause_shipment' ? '暂停发货' : '标记高危'}</p>
        {receipt ? <Link to={workspaceUrl('/business/inbox', workspace, { proposal: String(receipt.proposal_id) })}>
          查看待人工确认的提案
        </Link> : <Button disabled={Boolean(loading)} onClick={() => {
          const draft = result.draft;
          if (draft) void act('正在提交待确认提案…', async (signal) => {
            setReceipt(await post<Receipt>(api, exploration + '/drafts', draft, signal));
          });
        }}>提交责任人确认</Button>}
      </section>}
      {canSave && result.follow_up && <div className="knowledge-actions">
        <Button disabled={Boolean(loading)} onClick={() => setSaveKind('guide')}>保存为指导书</Button>
        <Button disabled={Boolean(loading)} onClick={() => setSaveKind('monitor')}>保存为监控卡片</Button>
      </div>}
      {saved && <p role="status">{saved.kind === 'guide' ? <>
        指导书已进入待启用流程。{' '}
        <Link to={workspaceUrl('/knowledge/rule-assets', workspace, { ruleTab: 'guide', asset: String(saved.guide) })}>查看指导书</Link>
      </> : '监控卡片已保存。'}</p>}
    </ExplorationResult>}
    {showAssets && <SavedExplorations api={api} workspace={workspace} revision={revision}
      onRun={(value) => { setPrepared(undefined); setResult(value); setReceipt(undefined); setSaved(undefined); }} />}
    {citation?.document_id && citation.page_no && <WorkbenchDrawer title="引用原文" size="compare" onDismiss={() => setCitation(undefined)}>
      <OriginalPage documentId={citation.document_id} filename={citation.filename ?? '原件'}
        initialPage={citation.page_no} transfer={transfer}
        evidence={citation.bbox ? [{ page_no: citation.page_no, bbox: citation.bbox, text: citation.excerpt ?? '' }] : []}
        context={[]} onAccessLost={(message) => {
          setCitation(undefined); setResult(undefined); setPrevious([]); setError(message);
        }} />
    </WorkbenchDrawer>}
    {saveKind && result?.follow_up && <SavePath kind={saveKind} api={api} token={result.follow_up}
      close={() => setSaveKind(undefined)} onSaved={(asset) => {
        setSaved({ kind: saveKind, guide: asset.guide_id }); setSaveKind(undefined);
        setShowAssets(true); setRevision((value) => value + 1);
      }} />}
  </>;
}

function ExplorationResult({ result, workspace, canRegisterGap, openCitation, children }: {
  result: Result; workspace?: number; canRegisterGap: boolean;
  openCitation: (item: Evidence) => void; children: ReactNode;
}) {
  const margin = result.metrics.find((item) => item.code === 'margin')?.value;
  return <Panel title="查证结果">
    <div className="exploration-result">
      <p aria-live="polite">{result.answer}</p>
      {!!result.metrics.length && <dl className="exploration-metrics">
        {result.metrics.map((item) => <div key={item.code}>
          <dt>{metricNames[item.code] ?? item.code}</dt>
          <dd>{item.value == null ? '待补依据' : item.unit === '比例'
            ? new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 }).format(Number(item.value))
            : `${item.value} ${item.unit}`}</dd>
        </div>)}
      </dl>}
      {margin && (result.chart?.some((item) => item.code === 'revenue') ?? false) &&
        <Suspense fallback={<p role="status">正在加载毛利图…</p>}>
          <Waterfall items={result.chart ?? []} margin={margin} />
        </Suspense>}
      {!!result.evidence.length && <section aria-label="查证依据">
        <h3>查证依据</h3>
        <ul className="exploration-evidence">{result.evidence.map((item, index) => <li
          key={`${item.source}-${item.record_id ?? item.document_id}-${item.evidence_id ?? index}`}>
          {item.document_id ? <Button onClick={() => openCitation(item)}>
            {item.filename} · 第 {item.page_no} 页
          </Button> : item.contract_no ? <Link to={workspaceUrl('/knowledge/contracts', workspace, {
            contract_no: item.contract_no, ...(item.source === 'contracts' && item.record_id
              ? { record_id: String(item.record_id) } : {}),
          })}>{item.contract_no}</Link> : item.source === 'rule'
            ? <Link to={workspaceUrl('/knowledge/rule-assets', workspace, { asset: String(item.record_id) })}>
              {item.title ?? item.record_id}
            </Link> : item.source === 'proposal'
              ? <Link to={workspaceUrl('/business/inbox', workspace, { proposal: String(item.record_id) })}>
                待办 {item.record_id}
              </Link> : <span>{item.title ?? item.order_no ?? item.record_id ?? item.source}</span>}
          {item.excerpt && <blockquote>{item.excerpt}</blockquote>}
        </li>)}</ul>
      </section>}
      <section aria-label="假设与限制">
        <h3>假设与限制</h3>
        <ul>{result.limitations.map((item) => <li key={item}>{item}</li>)}</ul>
        {result.guidance && (canRegisterGap
          ? <Link to={workspaceUrl('/data/quality', workspace, { section: 'gaps' })}>{result.guidance.label}</Link>
          : <p>请联系数据负责人补充依据。</p>)}
      </section>
      {children}
    </div>
  </Panel>;
}

function SavePath({ api, kind, token, close, onSaved }: {
  api: Api; kind: Asset['kind']; token: string; close: () => void; onSaved: (row: Asset) => void;
}) {
  const [title, setTitle] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const controller = useRef<AbortController>(null);
  useEffect(() => () => controller.current?.abort(), []);
  return <FormDrawer title={kind === 'guide' ? '保存指导书' : '保存监控卡片'}
    dirty={Boolean(title.trim())} onDismiss={pending ? undefined : close}>
    <form className="form-stack" onSubmit={(event) => {
      event.preventDefault();
      if (pending || !title.trim()) return;
      const request = new AbortController();
      controller.current = request;
      setPending(true);
      setError('');
      void post<Asset>(api, assetsPath, { kind, title, follow_up: token }, request.signal).then(onSaved)
        .catch((cause: unknown) => { if (!request.signal.aborted) setError(errorMessage(cause)); })
        .finally(() => { if (!request.signal.aborted) setPending(false); });
    }}>
      <Field label="名称"><input maxLength={120} value={title} required onChange={(event) => setTitle(event.target.value)} /></Field>
      {error && <Feedback error={error} />}
      <Button type="submit" variant="primary" disabled={pending || !title.trim()}>{pending ? '保存中…' : '保存'}</Button>
    </form>
  </FormDrawer>;
}
