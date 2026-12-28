import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { BusinessTable } from '../../../components/BusinessTable';
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { documentPath, type LibraryTransfer } from '../../knowledge/library/api';
import type { EvidenceReference } from '../../knowledge/review/api';
import { OriginalPage } from '../../knowledge/review/OriginalPage';
import { matchingFacts, relatedFactEvidence, type AnalysisTarget, type ContractFact } from './analysis-target';
import { displayTime, type DocumentEvidence, type Evidence, type Snapshot } from './api';

const Chart = lazy(() => import('./Charts'));

const metrics: Record<string, [string, string]> = {
  unshipped_quantity: ['待发量', '件'],
  awaiting_receipt_quantity: ['已发待签收量', '件'],
  shipment_difference: ['发收差额', '件'],
  overdue_receivables: ['已确认逾期', '元'],
  upcoming_receivables: ['即将到期', '元'],
  insufficient_receivables: ['资料不足的已知金额', '元'],
};
const kpis = {
  fulfillment: ['unshipped_quantity', 'awaiting_receipt_quantity', 'shipment_difference'],
  receivables: ['overdue_receivables', 'upcoming_receivables', 'insufficient_receivables'],
};
const sourceQuantities: Record<string, string> = {
  出库待核原单: '原单发货量',
  订单数量明细: '原单订单数量',
  订单数量待核明细: '原单订单数量',
  订单待核原单: '原单订单数量',
  框架合同约定数量: '原单约定数量',
  框架合同约定数量待核: '原单约定数量',
  合产分配: '原单分配数量',
};
const sourceDates: Record<string, string> = {
  订单待核原单: '原单约定交期',
  框架合同约定数量: '原单签订日期',
  框架合同约定数量待核: '原单签订日期',
};

export type OriginalEvidenceLocation = {
  documentId: number; evidenceId: number; version: string; evidencePage: number; openedPage: number | null;
};
type OriginalLocationControl = {
  value?: OriginalEvidenceLocation; onChange: (location?: OriginalEvidenceLocation) => void;
};

function OriginalEvidence({ api, transfer, item, location }: {
  api: Api; transfer: LibraryTransfer; item: DocumentEvidence; location?: OriginalLocationControl;
}) {
  const [lost, setLost] = useState('');
  const [localPage, setLocalPage] = useState(false);
  const saved = location?.value;
  const updateLocation = location?.onChange;
  const showPage = saved ? saved.openedPage !== null : localPage;
  const status = useResource<EvidenceReference>(
    api, `${documentPath(item.document_id)}/formal-evidence/${item.evidence_id}`,
  );
  useEffect(() => {
    if (status.errorStatus === 401 || status.errorStatus === 403 || status.errorStatus === 404) updateLocation?.();
  }, [status.errorStatus, updateLocation]);
  const accessLost = useCallback((message: string) => {
    setLost(message);
    updateLocation?.();
  }, [updateLocation]);
  function changePage(page: number | null) {
    if (saved) updateLocation?.({ ...saved, openedPage: page });
    else setLocalPage(page !== null);
  }
  return lost ? <Feedback error={lost} /> : <ResourceState state={status}>{(reference) => <>
    <dl className="analysis-detail-list">
      <div><dt>关联合同</dt><dd>{item.contract_no}</dd></div>
      <div><dt>留档原件版次</dt><dd>{item.document_version}</dd></div>
      <div><dt>依据</dt><dd>{item.label}</dd></div>
      <div><dt>依据状态</dt><dd>{reference.eligible_for_formal ? '分析时正式依据' : '历史依据'}</dd></div>
      <div><dt>引用位置</dt><dd>第 {item.page_no} 页</dd></div>
    </dl>
    {reference.corrected && <p className="analysis-warning">此依据已更正，下面保留分析时的原文位置。</p>}
    <blockquote>{item.text}</blockquote>
    {typeof URL.createObjectURL === 'function' ? <>
      <Button aria-expanded={showPage} onClick={() => changePage(showPage ? null : item.page_no)}>
        {showPage ? '收起整页原件' : '查看整页原件定位'}
      </Button>
      {showPage && <OriginalPage documentId={item.document_id} filename={item.filename} transfer={transfer}
        initialPage={saved?.openedPage ?? item.page_no} evidence={[item]} context={[]} onPage={changePage} onAccessLost={accessLost} />}
    </>
      : <p className="muted">当前环境暂无法打开整页原件。</p>}
  </>}</ResourceState>;
}

function TargetFacts({ result, target, contract, onEvidence }: {
  result: Snapshot; target: AnalysisTarget; contract?: ContractFact;
  onEvidence: (item: Evidence, trigger: HTMLButtonElement) => void;
}) {
  const [picked, setPicked] = useState<number>();
  const matches = matchingFacts(result, target);
  const chosenIndex = target.kind === 'contract' ? contract?.index : matches.length === 1 ? matches[0].index : undefined;
  const match = matches.find(({ index }) => index === (chosenIndex ?? picked));
  const related = match ? relatedFactEvidence(result, target, match.index, contract) : [];
  const uncertainContract = target.kind === 'contract' && chosenIndex === undefined;
  const title = (target.kind === 'order' ? '所选订单 ' : '所选合同 ') + target.number;
  return <Panel title={title}>
    {contract?.signingDatePending && <p className="analysis-warning">签约日待核</p>}
    {uncertainContract && <p className="analysis-warning">当前业务日及权限范围内无法核实所选合同的事实。</p>}
    {target.kind === 'order' && matches.length === 0 && <p className="muted">本次分析的可查范围内没有此单据的事实。</p>}
    {chosenIndex === undefined && matches.length > 0 && <>
      <p className="analysis-warning">{uncertainContract ? '可核对本次分析中的同号候选事实。'
        : '同号单据有多条可查事实，请选择要核对的一条。'}</p>
      <ul className="analysis-focus-options">{matches.map(({ row, index }, position) => <li key={index}>
        <Button aria-pressed={picked === index} onClick={() => setPicked(index)}>
          第 {position + 1} 条 · {row.category}{Object.entries(row.facts).map(([label, value]) => ' · ' + label + ' ' + value)}
        </Button>
      </li>)}</ul>
    </>}
    {match && <>
      {uncertainContract && <p>同号候选事实</p>}
      <p>{match.row.category}</p>
      <dl className="analysis-detail-list">{Object.entries(match.row.facts).map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      {related.length ? <div className="analysis-evidence">{related.map((item, index) =>
        <Button key={index} onClick={(event) => onEvidence(item, event.currentTarget)}>
          {item.kind === 'document' ? item.filename : item.kind === 'settlement' ? '人工补录说明'
            : item.label + ' · ' + item.raw_doc_no}
        </Button>)}</div> : <p className="muted">此单据暂无可定位依据。</p>}
    </>}
  </Panel>;
}

export default function AnalysisResultView({ result, api, transfer, target, contract, originalLocation }: {
  result: Snapshot; api: Api; transfer: LibraryTransfer; target?: AnalysisTarget; contract?: ContractFact; originalLocation?: OriginalLocationControl;
}) {
  const [localSelection, setLocalSelection] = useState<Evidence>();
  const saved = originalLocation?.value;
  const updateLocation = originalLocation?.onChange;
  const restored = saved && result.evidence.find((item) => item.kind === 'document' &&
    item.document_id === saved.documentId && item.evidence_id === saved.evidenceId &&
    item.document_version === saved.version && item.page_no === saved.evidencePage);
  const selected = saved ? restored : localSelection;
  useEffect(() => {
    if (saved && !restored) updateLocation?.();
  }, [saved, restored, updateLocation]);
  const drawer = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!selected) return;
    drawer.current?.focus();
    if (window.matchMedia?.('(max-width: 1179px)').matches) {
      drawer.current?.scrollIntoView?.({ block: 'start' });
    }
  }, [selected]);
  function selectEvidence(item: Evidence) {
    if (updateLocation && item.kind === 'document') {
      setLocalSelection(undefined);
      updateLocation({ documentId: item.document_id, evidenceId: item.evidence_id, version: item.document_version,
        evidencePage: item.page_no, openedPage: null });
    } else {
      updateLocation?.();
      setLocalSelection(item);
    }
  }
  function closeEvidence() {
    updateLocation?.();
    setLocalSelection(undefined);
    trigger.current?.focus();
  }
  const attribution = result.attribution;
  const attributedRow = attribution ? result.rows[attribution.row_index] : undefined;
  const sourceRow = selected?.kind === 'raw' && selected.fact_row_index != null
    ? result.rows[selected.fact_row_index] : undefined;
  return <div className="analysis-result">
    <div className="analysis-result-main">
      {target && <TargetFacts result={result} target={target} contract={contract} onEvidence={(item, button) => {
        trigger.current = button;
        selectEvidence(item);
      }} />}
      <dl className="analysis-meta">
        <div><dt>业务日期</dt><dd>{result.business_date}</dd></div>
        <div><dt>生效口径</dt><dd>{result.ruling_method === 'signed_quantity' ? '按签收量' : '按发货量'} · {result.ruling_version_id}</dd></div>
        <div><dt>生成时间</dt><dd>{displayTime(result.generated_at)}</dd></div>
        <div><dt>数据更新</dt><dd>{result.data_updated_at ? displayTime(result.data_updated_at) : '暂无记录'}</dd></div>
        <div><dt>数据批次</dt><dd>{result.batch_ids.length ? result.batch_ids.join('、') : '暂无'}</dd></div>
        <div><dt>源系统</dt><dd>{result.source_systems.length ? result.source_systems.join('、') : '暂无'}</dd></div>
      </dl>
      <div className="analysis-kpis">
        {kpis[result.scene].map((code) => {
          const [label, unit] = metrics[code];
          const value = result.metrics[code];
          return <section className="panel analysis-kpi" key={code} title={result.metric_definitions[code]}>
            <h2>{label}</h2>
            <p><strong>{value ?? '—'}</strong> {value != null && <span>{unit}</span>}</p>
          </section>;
        })}
      </div>
      <Panel title={target ? "场景整体结论与跟进" : "归因结论与跟进"}>
        {attribution && attributedRow && <div className="analysis-attribution">
          <p><strong>{attributedRow.number}</strong> · {attribution.reason}</p>
          <dl className="analysis-detail-list">{Object.entries(attributedRow.facts).map(([label, value]) =>
            <div key={label}><dt>{label}</dt><dd>{value}</dd></div>,
          )}</dl>
          <div className="analysis-evidence">{attribution.evidence_indices.map((index) => {
            const item = result.evidence[index];
            return item && <Button key={index} aria-expanded={selected === item} onClick={(event) => {
              trigger.current = event.currentTarget;
              selectEvidence(item);
            }}>核对{item.kind === 'document' ? `合同依据 · ${item.label}`
              : item.kind === 'settlement' ? '人工补录' : item.label}</Button>;
          })}</div>
        </div>}
        <p className="analysis-conclusion">{result.narrative}</p>
        {result.framework_execution && <dl className="analysis-framework">
          <div>
            <dt>框架合同执行率</dt>
            <dd>{result.framework_execution.rate === null ? '暂不可核算'
              : new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 })
                .format(Number(result.framework_execution.rate))}</dd>
          </div>
          <div>
            <dt>{result.framework_execution.rate === null ? '缺少依据' : '核算依据'}</dt>
            {result.framework_execution.rate === null
              ? result.framework_execution.reasons.map((reason) => <dd className="muted" key={reason}>{reason}</dd>)
              : <dd className="muted">已交付 {result.framework_execution.delivered_quantity} 件 ÷ 合同约定 {result.framework_execution.agreed_quantity} 件</dd>}
          </div>
        </dl>}
        <Suspense fallback={<p role="status" className="muted">正在加载图表…</p>}>
          <div className="analysis-charts" role="img" aria-label={`${result.chart.title}与${result.trend.title}`}>
            <Chart data={result.chart} />
            <Chart data={result.trend} trend />
          </div>
        </Suspense>
        {result.rows.length ? <BusinessTable id="analysisFacts" className="analysis-facts" rows={result.rows.map((row, index) => ({ ...row, tableId: index }))}
          rowKey="tableId" columns={[
            { title: '业务单号', dataIndex: 'number', copyable: true, ellipsis: true },
            { title: '状态', dataIndex: 'category' },
            { title: '核对明细', key: 'facts', render: (_, row) => <dl>{Object.entries(row.facts).map(([label, value]) =>
              <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl> },
          ]} /> : <p className="muted">当前范围暂无可核对单据。</p>}
      </Panel>
      <Panel title="数据自洽校验与口径告警">
        <ul className="analysis-checks">{result.checks.map((check) => <li key={check.label}>
          <span className={check.passed ? 'analysis-passed' : 'analysis-warning'}>{check.passed ? '通过' : '待核对'}</span>
          <span>{check.label} · {check.detail}</span>
        </li>)}</ul>
        {result.warnings.length > 0 && <ul className="analysis-warnings">
          {result.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
        </ul>}
      </Panel>
      <details className="panel analysis-assumptions">
        <summary>假设与限制</summary>
        <ul>{result.limitations.map((limitation) => <li key={limitation}>{limitation}</li>)}</ul>
      </details>
      <Panel title="原始单据与合同依据">
        {result.evidence_notice && <p className="analysis-warning">{result.evidence_notice}</p>}
        <div className="analysis-evidence">
          {result.evidence.map((item, index) => {
            const key = item.kind === 'document' ? `document/${item.evidence_id}`
              : item.kind === 'settlement' ? `settlement/${item.revision_id}`
              : `raw/${index}`;
            const row = item.kind === 'raw' && item.fact_row_index != null ? result.rows[item.fact_row_index] : undefined;
            const related = item.kind === 'raw' && row
              ? row.facts['销售订单'] ?? (row.number !== item.business_no ? row.number : undefined)
              : undefined;
            const label = item.kind === 'document' ? item.filename
              : item.kind === 'settlement' ? `人工补录说明 · ${item.contract_no}`
                : `${item.label} · ${item.raw_doc_no}${related ? ` · ${related}` : ''}`;
            return <Button key={key} aria-expanded={selected === item} onClick={(event) => {
              trigger.current = event.currentTarget;
              selectEvidence(item);
            }}>
              {label}
            </Button>;
          })}
        </div>
        {!result.evidence.length && !result.evidence_notice && <p className="muted">暂无可定位的原始依据。</p>}
      </Panel>
    </div>
    {selected && <WorkbenchDrawer title="原始依据" size={selected.kind === 'document' ? 'compare' : 'detail'}
      onDismiss={closeEvidence} hideClose><div ref={drawer} tabIndex={-1}>
      <div className="panel-heading"><h2>{selected.kind === 'document' ? '合同原文定位'
        : selected.kind === 'settlement' ? '人工补录说明' : '原始单据'}</h2>
        <Button onClick={closeEvidence}>关闭依据</Button>
      </div>
      <div className="panel-body">{selected.kind === 'document' ? <OriginalEvidence
        key={selected.evidence_id} api={api} transfer={transfer} item={selected} location={restored ? originalLocation : undefined} />
        : selected.kind === 'settlement' ? <dl className="analysis-detail-list">
          <div><dt>关联合同</dt><dd>{selected.contract_no}</dd></div>
          <div><dt>补录记录</dt><dd>{selected.revision_id} · 第 {selected.version} 次</dd></div>
          <div><dt>补录人</dt><dd>{selected.username}</dd></div>
          <div><dt>补录时间</dt><dd>{displayTime(selected.created_at)}</dd></div>
          <div><dt>情况说明</dt><dd>{selected.explanation}</dd></div>
        </dl> :
        <dl className="analysis-detail-list">
          <div><dt>原始单号</dt><dd>{selected.raw_doc_no}</dd></div>
          <div><dt>业务单号</dt><dd>{selected.business_no}</dd></div>
          <div><dt>来源</dt><dd>{selected.source_system}</dd></div>
          <div><dt>落仓批次</dt><dd>{selected.batch_id}</dd></div>
          {selected.observed_date &&
            <div><dt>{sourceDates[selected.label] ?? '原单日期'}</dt><dd>{selected.observed_date}</dd></div>}
          {selected.observed_quantity != null && <div>
            <dt>{sourceQuantities[selected.label] ?? '原单签收量'}</dt>
            <dd>{selected.observed_quantity} 件</dd>
          </div>}
          {selected.observed_amount != null && <div><dt>原单到账金额</dt><dd>{selected.observed_amount} 元</dd></div>}
          {selected.review_reason && <div><dt>待核原因</dt><dd>{selected.review_reason}</dd></div>}
          {(selected.observed_repetitions ?? 1) > 1 &&
            <div><dt>同批原始记录出现次数</dt><dd>{selected.observed_repetitions}</dd></div>}
          {sourceRow && <>
            <div><dt>关联业务单号</dt><dd>{sourceRow.number}</dd></div>
            <div><dt>{sourceRow.category}</dt>
              {Object.entries(sourceRow.facts).map(([label, value]) => <dd key={label}>{label} · {value}</dd>)}
            </div>
          </>}
        </dl>}</div>
    </div></WorkbenchDrawer>}
  </div>;
}
