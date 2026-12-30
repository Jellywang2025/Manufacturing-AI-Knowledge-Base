import { Alert, Button, Descriptions, Space, Spin, Typography } from 'antd';
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { reportRead } from '../analytics/reports/api';
import { riskNames, type Content } from '../rule-assets/api';
import { contractQuery } from '../knowledge/contracts/api';
import { Correction, CitationDrawer } from '../knowledge/chat/CitationDrawer';
import type { Answer, Citation } from '../knowledge/chat/api';
import '../knowledge/chat/knowledge-chat.css';
import '../knowledge/review/review.css';
import { mappingHistoryRevision, useMappingRestoreAccess } from '../ontology/mapping/history-access';
import { activatePermission, canReadMapping, endpoints, type Version } from '../ontology/mapping/types';
import { canReadRulings } from '../ontology/rulings/types';
import { MetricSeries } from '../ontology/open/MetricSeries';
import type { MetricSeries as Series } from '../ontology/open/metricTypes';
import '../ontology/open/open.css';
import { yuan } from '../otc/api';
import { ApiError, errorMessage } from '../../lib/api';
import { businessSourceName } from '../../lib/business-source';
import { useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { paths } from '../../routes/registry';
import { detailPath, historyNumber, historyQuery, type AuditCategory, type Changes, type HistorySelection } from './api';
import { historyDate, sources, statusLabel, type Kind } from './catalog';
import { useHistoryRequestApi } from './use-history-recheck';

const Diff = lazy(async () => ({ default: (await import('../../components/diff/ChangeDiff')).ChangeDiff }));
const ImHistoryData = lazy(async () => ({ default: (await import('../im/ImPage')).HistoryData }));
const AssetContent = lazy(async () => ({ default: (await import('../rule-assets/AssetDetails')).ContentDetails }));
const MetricVersionDiff = lazy(async () => ({
  default: (await import('../ontology/open/MetricVersionDiff')).MetricVersionDiff,
}));
type RecordData = Record<string, unknown>;
type Fields = Record<string, string>;

const assetVersion = { title: '名称', version: '版本', summary: '摘要', actor_id: '保存人编号', created_at: '保存时间' };
const assetEvent = { title: '名称', version: '版本', action: '操作', status: '状态', reason: '意见',
  actor_id: '操作人编号', created_at: '操作时间' };
const exceptionRecord = { object_id: '原单编号', risk: '业务对象', proposal_id: '提案编号', status: '状态',
  reason: '特批理由', expires_on: '有效期至', actor_id: '登记人编号', created_at: '登记时间',
  revoked_by: '撤销人编号', revoked_at: '撤销时间' };
const imRecord = { title: '事项', status: '状态', actor_id: '操作人编号', created_at: '记录时间' };
const eventRecord = { version: '版本', status: '状态', actor_id: '操作人编号', created_at: '记录时间' };

const fields: Record<Kind, Fields> = {
  rule_rule_version: assetVersion, rule_guide_version: assetVersion,
  rule_rule_event: assetEvent, rule_guide_event: assetEvent,
  rule_exception: exceptionRecord, rule_exception_revoked: exceptionRecord,
  harness_proposal: { proposal_id: '提案编号', action: '操作', status: '状态', actor_id: '处置人编号', at: '处置时间' },
  im_provider: imRecord, im_sync: imRecord, im_binding: imRecord, im_delivery: imRecord, im_receipt: imRecord,
  im_replay: imRecord, im_sandbox: imRecord,
  external_run: { order_no: '销售订单', amount: '金额（元）', mode: '放权模式', status: '状态',
    operator_id: '经办人编号', created_at: '登记时间' },
  external_run_event: { ...eventRecord, event: '动作', step_id: '步骤编号' },
  external_connector: eventRecord, external_control: eventRecord,
  margin_change: { order_no: '销售订单', status: '事项', actor_id: '经办人编号', created_at: '登记时间' },
  transfer_record: { ...eventRecord, updated_at: '最后变更' },
  exploration_asset: { version: '版本', status: '状态', actor_id: '保存人编号', at: '记录时间' },
  quality_check: { overall_score: '综合质量得分', alignment_rate: '对齐率', created_at: '体检时间' },
  batch: { batch_id: '批次编号', source_system: '来源系统', target_table: '落仓表',
    filename: '文件', sheet_name: '工作表', row_count: '行数', status: '状态', created_at: '落仓时间' },
  mapping_version: { id: '版本编号', created_by: '发布人编号', created_at: '发布时间' },
  object_version: { version: '对象版本', actor_id: '配置人编号', created_at: '配置时间' },
  form_entry: { id: '补录编号', object_version: '对象版本', actor_id: '补录人编号', created_at: '补录时间' },
  ruling_card: { id: '卡片编号', name: '裁决名称' },
  ruling_version: { version: '修订版本', method: '口径', definition: '业务定义',
    effective_on: '生效日', confirmed_by_name: '确认人', confirmed_at: '确认时间' },
  metric_card: { name: '裁决名称', status: '状态', owner_user_id: '负责人编号' },
  metric_spec: { label: '指标名称', version: '声明版本', unit: '单位', object_code: '来源对象' },
  metric_version: { version: '签字版本', definition: '业务口径', effective_on: '生效日',
    confirmed_by_name: '签字人', confirmed_at: '签字时间' },
  metric_snapshot: { business_date: '业务日', mode: '结果类型', actor_id: '登记人编号', created_at: '登记时间' },
  governance_draft: { title: '事项', status: '状态', created_at: '发起时间',
    decided_at: '审批时间', applied_document_id: '已归档资料编号' },
  data_gap_supplement: { filename: '补录文件', status: '状态', row_count: '补录行数', created_at: '登记时间' },
  settlement_revision: { version: '补录版本', due_date: '到期日', trigger_date: '触发日',
    payment_node: '付款节点', confirmed_amount: '确认金额', explanation: '补录说明' },
  ocr_calibration: { field: '校准字段', actor_name: '操作人', created_at: '校准时间' },
  contract: { contract_no: '合同号', customer_name: '客户', signed_date: '签订日', contract_amount: '合同金额',
    source_batch_id: '来源批次', source_record_no: '来源记录编号' },
  otc_commitment_reschedule: { contract_no: '合同号', sales_order_no: '销售订单号', status: '状态',
    old_customer_promised_receipt_date: '原客户收货承诺日', new_customer_promised_receipt_date: '协商后客户收货承诺日',
    evidence_reference: '改期依据', actor_id: '经办人编号', created_at: '登记时间' },
  otc_commitment_event: { action: '操作', status: '承诺状态', actor_id: '经办人编号', created_at: '操作时间' },
  otc_bank_claim: { receipt_id: '流水记录编号', evidence_reference: '认领依据', actor_id: '经办人编号', created_at: '认领时间' },
  otc_receipt_event: { action: '操作', status: '流水状态', actor_id: '经办人编号', created_at: '操作时间' },
  report: { title: '报告标题', scene: '分析场景', saved_at: '保存时间', generated_at: '生成时间' },
  report_share: { action: '动作', actor_id: '分享操作人编号', created_at: '操作时间' },
  question: {},
  audit: { action_label: '动作', actor_name: '操作人', ip: '来源 IP', created_at: '操作时间',
    id: '审计编号', request_id: '请求追踪号', resource_id: '关联记录编号' },
};

function summary(kind: Kind, row: RecordData) {
  return Object.entries(fields[kind]).map(([key, label]) => {
    const value = formatted(key, row[key]);
    const copyable = (kind === 'audit' && key === 'id') || (kind === 'contract' && key === 'contract_no');
    return { key, label, children: copyable ? <Typography.Text copyable>{value}</Typography.Text> : value };
  });
}

function formatted(key: string, value: unknown) {
  if (value == null || value === '') return '—';
  if (typeof value === 'string') {
    if (key === 'target_table') return businessSourceName(value);
    if (key === 'mode') return value === 'published' ? '按日发布' : statusLabel(value);
    if ((key === 'at' || key.endsWith('_at')) && Number.isFinite(Date.parse(value))) return historyDate(value);
    if (key === 'risk' && (value === 'receivable' || value === 'commitment')) return riskNames[value];
    if (['status', 'action', 'scene', 'method'].includes(key)) return statusLabel(value);
    return value;
  }
  if (typeof value === 'number') return key === 'alignment_rate' ? value + '%' : String(value);
  return '—';
}

function asRecord(value: unknown): RecordData | undefined {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as RecordData : undefined;
}

function descriptions(values: RecordData, labels: RecordData = {}) {
  return <Descriptions column={1} size="small" items={Object.entries(values).map(([key, value]) => ({
    key, label: typeof labels[key] === 'string' ? labels[key] : key, children: formatted('', value),
  }))} />;
}

function ontologyDetail(kind: Kind, data: RecordData) {
  if (kind === 'form_entry') return descriptions(asRecord(data.values) ?? {}, asRecord(data.field_labels));
  if (kind === 'object_version') {
    const definition = asRecord(data.definition);
    if (!definition) return null;
    const names = (items: unknown) => Array.isArray(items)
      ? items.map((item) => asRecord(item)?.name).filter(Boolean).join('、') : '';
    return descriptions({ 对象名称: definition.name, 状态: definition.active ? '启用' : '停用',
      属性: names(definition.fields), 关系: names(definition.relations) });
  }
  if (kind === 'metric_card') return descriptions({
    指标: asRecord(data.spec)?.label, 当前生效口径: asRecord(data.effective)?.definition,
    最新签字口径: asRecord(data.latest)?.definition,
  });
  if (kind === 'metric_spec' && Array.isArray(data.candidates)) {
    return <Descriptions column={1} size="small" title="候选口径" items={data.candidates.map((item, index) => ({
      key: index, label: formatted('', asRecord(item)?.label), children: formatted('', asRecord(item)?.expression),
    }))} />;
  }
  if (kind === 'metric_version') {
    const { candidate, definition, expression, previous_candidate, old_definition, previous_expression } = data;
    if (typeof candidate !== 'string' || typeof definition !== 'string' || typeof expression !== 'string'
      || !(previous_candidate === null && old_definition === null && previous_expression === null
        || typeof previous_candidate === 'string' && typeof old_definition === 'string' && typeof previous_expression === 'string')) {
      return <Alert type="warning" showIcon message="口径版本信息不完整，无法对比" />;
    }
    return <Suspense fallback={<Spin aria-label="正在加载口径对比" />}>
      <MetricVersionDiff version={{ candidate, definition, expression, previous_candidate, old_definition, previous_expression }} />
    </Suspense>;
  }
  if (kind === 'metric_snapshot') {
    const result = asRecord(data.result);
    if (result && Array.isArray(result.points) && Array.isArray(result.sources)) {
      return <MetricSeries series={[result as Series]} />;
    }
  }
  return null;
}

function exactRecord(payload: unknown, { kind, id, parent }: HistorySelection): RecordData | undefined {
  const exact = (value: unknown) => {
    const row = asRecord(value);
    if (kind === 'external_connector') {
      return row && String(row.version) === id && asRecord(row.snapshot)?.id === parent ? row : undefined;
    }
    if (kind === 'form_entry' && row?.object_id !== parent) return;
    if (kind === 'otc_bank_claim' && row?.receipt_id !== parent) return;
    if (kind === 'harness_proposal' && row?.proposal_id !== parent) return;
    if (kind.startsWith('im_') && row?.kind !== kind.slice(3)) return;
    if ((kind.startsWith('rule_rule_') || kind.startsWith('rule_guide_')) && row?.asset_id !== parent) return;
    if (kind === 'rule_exception_revoked' && row?.status !== 'revoked') return;
    return row && String(kind === 'batch' ? row.batch_id : row.id) === id ? row : undefined;
  };
  if (kind === 'otc_commitment_reschedule') {
    const commitment = asRecord(payload);
    if (!commitment || commitment.id !== parent || !Array.isArray(commitment.reschedules)) return;
    const event = commitment.reschedules.map(exact).find(Boolean);
    return event && { ...event, contract_no: commitment.contract_no, sales_order_no: commitment.sales_order_no };
  }
  if (!Array.isArray(payload)) return exact(payload);
  return payload.map(exact).find(Boolean);
}

function Allocations({ rows }: { rows: unknown[] }) {
  return <>{rows.map((value, index) => {
    const row = asRecord(value);
    if (!row) return null;
    return <Descriptions key={index} column={1} size="small" title={'分摊明细 ' + (index + 1)} items={[
      { key: 'contract', label: '合同号', children: formatted('', row.contract_no) },
      { key: 'amount', label: '认领金额', children: typeof row.amount === 'string' ? yuan(row.amount) : '—' },
      { key: 'batch', label: '来源批次', children: formatted('', row.source_batch_id) },
      { key: 'source', label: '原单编号', children: formatted('', row.source_record_no) },
    ]} />;
  })}</>;
}

function diffText(snapshot: RecordData) {
  return JSON.stringify(Object.fromEntries(Object.entries(snapshot).sort(([left], [right]) => left.localeCompare(right))), null, 2);
}

function FieldChanges({ changes }: { changes: unknown }) {
  const diff = asRecord(changes) as Changes | undefined;
  if (!diff || (!diff.before && !diff.after)) return <p>该记录没有字段变更。</p>;
  return <Suspense fallback={<Spin aria-label="正在加载字段对比" />}>
    <Diff before={diffText(diff.before ?? {})} after={diffText(diff.after ?? {})} />
  </Suspense>;
}

function sourceLink(selection: HistorySelection, row: RecordData, context: PageContext) {
  const { kind, id, parent } = selection;
  const from = (path: string, values: Record<string, string> | URLSearchParams) => {
    const params = new URLSearchParams(values);
    if (context.profile.is_fde_admin && context.workspace) params.set('workspace', String(context.workspace.id));
    return params.size ? path + '?' + params : path;
  };
  switch (kind) {
    case 'batch': return from(paths.sources, { section: 'sources', batch: id });
    case 'rule_rule_version': case 'rule_rule_event': case 'rule_guide_version': case 'rule_guide_event':
      return parent ? from(paths.ruleAssets, { asset: String(parent), ruleTab: kind.startsWith('rule_guide_') ? 'guide' : 'rule' }) : undefined;
    case 'rule_exception': case 'rule_exception_revoked':
      return from(paths.ruleAssets, { ruleTab: 'exceptions', exception: id });
    case 'harness_proposal': return parent ? from(paths.inbox, { proposal: String(parent) }) : undefined;
    case 'external_run': return from(paths.externalActions, { externalRun: id });
    case 'external_run_event': return parent ? from(paths.externalActions, {
      externalRun: String(parent), externalRunTab: 'history', externalRunEvent: id,
    }) : undefined;
    case 'external_connector': return parent ? from(paths.externalActions, {
      externalTab: 'connectors', externalConnector: String(parent), externalConnectorTab: 'history', externalConnectorVersion: id,
    }) : undefined;
    case 'external_control': return from(paths.externalActions, {});
    case 'margin_change': return from(paths.margin, typeof row.order_no === 'string' ? { order_no: row.order_no } : {});
    case 'transfer_record': return from(paths.settings, {});
    case 'exploration_asset': return from(paths.knowledgeChat, {});
    case 'im_provider': case 'im_sync': case 'im_binding': case 'im_delivery':
    case 'im_receipt': case 'im_replay': case 'im_sandbox': return from(paths.im, {});
    case 'object_version': return canReadMapping(context.profile) ? from(paths.dataMapping, {}) : undefined;
    case 'form_entry': return context.allows('ontology:object:read') ? from(paths.dataForms, {}) : undefined;
    case 'metric_card': case 'metric_spec': case 'metric_version': case 'metric_snapshot':
      return canReadRulings(context.profile) ? from(paths.dataMetrics, {}) : undefined;
    case 'otc_commitment_event': case 'otc_commitment_reschedule': case 'otc_receipt_event': case 'otc_bank_claim':
      return context.allows(sources[kind].permission) ? from(paths.commitments, {}) : undefined;
    case 'contract': return typeof row.contract_no === 'string'
      ? from(paths.contracts, new URLSearchParams(contractQuery(row.contract_no, id))) : undefined;
    case 'report': return context.allows(reportRead) ? from(paths.reports, { report_id: id }) : undefined;
    case 'report_share': return parent && context.allows(reportRead)
      ? from(paths.reports, { report_id: String(parent) }) : undefined;
    case 'ocr_calibration': return parent ? from(paths.library + '/' + parent, {}) : undefined;
    case 'governance_draft': return from(paths.fdeGovernance, { draft: id });
    default: return undefined;
  }
}

function restoreLink(id: string, context: PageContext, pairedId?: number) {
  const params = new URLSearchParams({ [historyQuery('restore')]: id });
  if (pairedId !== undefined) params.set(historyQuery('restorePeer'), String(pairedId));
  if (context.profile.is_fde_admin && context.workspace) params.set('workspace', String(context.workspace.id));
  return paths.dataMapping + '?' + params;
}

const accessRejected = (status: number | undefined) => status === 401 || status === 403 || status === 404;

export function MappingComparison({ context, before, after, revision, onAccessLost, close }: {
  context: PageContext; before: number; after: number; revision: number; onAccessLost: () => void; close: () => void;
}) {
  const api = useHistoryRequestApi(context.api);
  const versionRevision = mappingHistoryRevision(revision);
  const older = useResource<Version>(api, endpoints + '/versions/' + before, versionRevision);
  const newer = useResource<Version>(api, endpoints + '/versions/' + after, versionRevision);
  const mayRestore = useMappingRestoreAccess(api, context.allows(activatePermission), revision);
  const wrongVersion = (older.value !== undefined && older.value?.id !== before)
    || (newer.value !== undefined && newer.value?.id !== after);
  const rejected = wrongVersion || accessRejected(older.errorStatus) || accessRejected(newer.errorStatus);
  useEffect(() => { if (rejected) onAccessLost(); }, [onAccessLost, rejected]);
  const error = older.error ?? newer.error ?? (wrongVersion ? '当前范围内没有指定的映射版本' : undefined);
  const versions = !older.pending && !newer.pending && older.value?.id === before && newer.value?.id === after
    ? [older.value, newer.value] as const : null;
  return <WorkbenchDrawer title="映射版本对比" size="compare" onDismiss={close}>
    {error ? <Alert showIcon type="error" message={error} /> : versions ? <>
      <Suspense fallback={<Spin aria-label="正在加载版本对比" />}>
        <Diff before={versions[0].yaml} after={versions[1].yaml}
          beforeTitle={'基准版本 ' + before} afterTitle={'对比版本 ' + after} />
      </Suspense>
      {mayRestore && <Space wrap>
        <Link to={restoreLink(String(before), context, after)}>恢复版本 {before} 为草稿</Link>
        <Link to={restoreLink(String(after), context, before)}>恢复版本 {after} 为草稿</Link>
      </Space>}
    </> : <Spin aria-label="正在读取映射版本" />}
  </WorkbenchDrawer>;
}

type Reading =
  | { phase: 'answer'; answer: Answer }
  | { phase: 'preview'; answer: Answer; source: Citation; ready: boolean }
  | { phase: 'loading' }
  | { phase: 'error'; message: string };

type CitationCheck = {
  id: number;
  anchor?: Pick<Citation, 'document_id' | 'page_no' | 'preview_url'>;
};

function AnswerDetails({ answer, request, context, onAccessLost }: {
  answer: Answer; request: string; context: PageContext; onAccessLost: () => void;
}) {
  const [reading, setReading] = useState<Reading>({ phase: 'answer', answer });
  const active = useRef<AbortController>(null);
  const generation = useRef(0);
  const mounted = useRef(false);
  const api = context.api;
  const answerId = answer.id;
  const cancel = useCallback(() => {
    generation.current += 1;
    active.current?.abort();
  }, []);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; cancel(); };
  }, [cancel]);
  const reject = useCallback((message: string) => {
    if (!mounted.current) return;
    cancel();
    setReading({ phase: 'error', message });
    onAccessLost();
  }, [cancel, onAccessLost]);

  const verify = useCallback(async (check?: CitationCheck) => {
    if (!mounted.current) return;
    cancel();
    const controller = new AbortController();
    active.current = controller;
    const attempt = generation.current;
    const signal = controller.signal;
    const isCurrent = () => mounted.current && generation.current === attempt && !signal.aborted;
    if (!check?.anchor) setReading({ phase: 'loading' });
    try {
      const current = await api<Answer>(request, { signal });
      if (!isCurrent()) return;
      if (current.id !== answerId) throw new ApiError(404, '当前回答不存在或无权访问');
      if (!check) {
        setReading({ phase: 'answer', answer: current });
        return;
      }
      const source = await api<Citation>(request + '/citations/' + check.id, { signal });
      if (!isCurrent()) return;
      const anchor = check.anchor;
      if (source.id !== check.id || !current.citations.some((item) =>
        item.id === check.id && item.document_id === source.document_id)
        || (anchor && (anchor.document_id !== source.document_id
          || anchor.page_no !== source.page_no || anchor.preview_url !== source.preview_url))) {
        throw new ApiError(404, '引用不存在、位置已变更或无权访问');
      }
      setReading({ phase: 'preview', source, ready: Boolean(anchor), answer: {
        ...current, citations: current.citations.map((item) => item.id === check.id ? source : item),
      } });
    } catch (error) {
      if (!isCurrent()) return;
      if (error instanceof ApiError && accessRejected(error.status)) reject(error.message);
      else setReading({ phase: 'error', message: errorMessage(error) });
    }
  }, [api, answerId, cancel, reject, request]);

  const source = reading.phase === 'preview' ? reading.source : undefined;
  const id = source?.id;
  const documentId = source?.document_id;
  const pageNo = source?.page_no;
  const previewUrl = source?.preview_url ?? null;
  const sourceReady = useCallback(() => {
    if (id === undefined || documentId === undefined || pageNo === undefined) return;
    void verify({ id, anchor: { document_id: documentId, page_no: pageNo, preview_url: previewUrl } });
  }, [documentId, id, pageNo, previewUrl, verify]);
  const sourceLoading = useCallback(() => {
    if (!mounted.current) return;
    cancel();
    setReading((current) => current.phase === 'preview' ? { ...current, ready: false } : current);
  }, [cancel]);
  const current = reading.phase === 'answer' || (reading.phase === 'preview' && reading.ready)
    ? reading.answer : undefined;

  return <>
    {reading.phase === 'loading' && <Spin aria-label="正在验证问答和引用权限" />}
    {reading.phase === 'error' && <Alert showIcon type="error" message={reading.message} />}
    {current && <>
      <Typography.Title level={4}>{current.question}</Typography.Title>
      <Typography.Paragraph className="history-answer">{current.answer}</Typography.Paragraph>
      {current.citations.length > 0 && <Space direction="vertical">
        {current.citations.map((item) => <div key={item.id}>
          <Button type="link" onClick={() => { void verify({ id: item.id }); }}>{item.filename} · 第 {item.page_no} 页</Button>
          <Correction citation={item} />
        </div>)}
      </Space>}
    </>}
    {reading.phase === 'preview' && <CitationDrawer key={reading.source.id} api={api} citation={reading.source}
      transfer={context.libraryTransfer} ready={reading.ready} onClose={() => { void verify(); }}
      onLoading={sourceLoading} onLoaded={sourceReady} onAccessLost={reject} />}
  </>;
}

export function HistoryDetails({ context, selection, close, auditCategory, revision, onAccessLost }: {
  context: PageContext; selection: HistorySelection; close: () => void; auditCategory?: AuditCategory;
  revision: number; onAccessLost: () => void;
}) {
  const kind = selection.kind;
  const url = context.workspace ? detailPath(context.workspace.id, selection, auditCategory) : null;
  const api = useHistoryRequestApi(context.api);
  const mayRestore = useMappingRestoreAccess(api, kind === 'mapping_version' && context.allows(activatePermission), revision);
  const detail = useResource<unknown>(api, url, kind === 'mapping_version' ? mappingHistoryRevision(revision) : revision);
  const data = detail.pending || detail.error ? undefined : exactRecord(detail.value, selection);
  const missing = detail.value !== undefined && !data;
  const rejected = missing || accessRejected(detail.errorStatus);
  useEffect(() => { if (rejected) onAccessLost(); }, [onAccessLost, rejected]);
  const link = data && sourceLink(selection, data, context);
  const error = detail.error ?? (!url || missing ? '当前范围内没有这条历史记录' : undefined);
  const calibration = kind === 'ocr_calibration' && data;
  const snapshot = kind.startsWith('rule_') && data ? asRecord(data.content ?? asRecord(data.snapshot)?.content) : undefined;
  const platform = kind.startsWith('im_') && data ? asRecord(data.detail) : undefined;
  return <WorkbenchDrawer title={sources[kind].label + '详情'} size={kind === 'audit' || kind === 'mapping_version' ? 'compare' : 'detail'} onDismiss={close}>
    {error ? <Alert type="error" showIcon message={error} /> : data ? <div className="history-record">
      {kind !== 'question' && <Descriptions column={1} size="small" items={summary(kind, data)} />}
      {ontologyDetail(kind, data)}
      {snapshot && <Suspense fallback={<Spin aria-label="正在读取版本快照" />}>
        <AssetContent content={snapshot as Content} />
      </Suspense>}
      {['harness_proposal', 'margin_change', 'exploration_asset'].includes(kind) && <FieldChanges changes={data} />}
      {kind.startsWith('external_') && data.snapshot != null &&
        <FieldChanges changes={{ before: data.before, after: data.snapshot }} />}
      {kind === 'transfer_record' && <FieldChanges changes={{ after: { 变更: data.diff, 冲突: data.conflicts } }} />}
      {kind === 'external_run' && Array.isArray(data.steps) && <FieldChanges changes={{ after: { 步骤: data.steps } }} />}
      {kind === 'im_binding' && <FieldChanges changes={platform} />}
      {kind !== 'im_binding' && platform && <Suspense fallback={<Spin aria-label="正在读取平台详情" />}>
        <ImHistoryData values={platform} />
      </Suspense>}
      {kind === 'question' && url && <AnswerDetails key={revision} answer={data as Answer} request={url}
        context={context} onAccessLost={onAccessLost} />}
      {kind === 'quality_check' && Array.isArray(data.issues) && <p>发现 {data.issues.length} 项需核查的问题。</p>}
      {kind === 'mapping_version' && typeof data.yaml === 'string' && <>
        <pre tabIndex={0}>{data.yaml}</pre>
        {mayRestore && historyNumber(selection.id) && <Link to={restoreLink(selection.id, context)}>恢复为草稿</Link>}
      </>}
      {(kind === 'audit' || kind === 'report_share') && <FieldChanges changes={data.diff} />}
      {(kind === 'otc_commitment_event' || kind === 'otc_receipt_event') && <FieldChanges changes={data} />}
      {kind === 'otc_bank_claim' && Array.isArray(data.allocations) && <Allocations rows={data.allocations} />}
      {calibration && ('old_value' in calibration || 'new_value' in calibration) && <FieldChanges changes={{
        before: { value: calibration.old_value }, after: { value: calibration.new_value },
      }} />}
      {link && <Link to={link}>前往业务页面</Link>}
    </div> : <Spin aria-label="正在读取历史详情" />}
  </WorkbenchDrawer>;
}
