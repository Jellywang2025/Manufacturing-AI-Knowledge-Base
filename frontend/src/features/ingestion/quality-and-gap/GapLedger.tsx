import { Download, FileUp, Plus } from 'lucide-react';
import { useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { ConfirmDialog, FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation } from '../../../lib/use-resource';
import type { IngestionTransfer } from '../extract-and-load/api';
import {
  countText, download, gaps, gapStatuses, gapTypes, tableName, type DataGap, type GapInput, type GapStatus, type QualityIssue,
} from './api';

export type GapPermissions = { canRead: boolean; canWrite: boolean; canUpload: boolean };
export type GapRepairFact = { code: 'missing_receipt_date'; orderNo: string; shipmentNo: string } |
  { code: 'missing_production_allocation'; workOrderNo: string };
export type GapCompletion = 'resolved' | 'deleted';
type GapDraft = Partial<Record<string, string>>;

function netChanges(draft: GapDraft, current: DataGap): GapDraft {
  return Object.fromEntries(Object.entries(draft).filter(([name, value]) =>
    value?.trim() !== String(current[name as keyof DataGap] ?? '').trim()));
}

const supplementInstructions = {
  missing_receipt_date: '填写发货单号、客户签收日期，备注选填。',
  missing_production_allocation: '填写工单号、销售订单号与该订单从该工单获得的累计实际分货数量，备注选填。',
  custom: '填写原始单号与需补录的信息，备注选填。',
};

// 与最小取数清单中各类单据的原始业务键一致。
const documentKeys: Readonly<Record<string, string>> = {
  raw_customers: 'customer_no', raw_contracts: 'contract_no', raw_opportunities: 'opportunity_no',
  raw_sales_orders: 'sales_order_no', raw_work_orders: 'work_order_no', raw_production_allocations: 'allocation_no',
  raw_shipments: 'shipment_no', raw_invoices: 'invoice_no', raw_payments: 'payment_no',
};
const traceFields = new Set(['source_system', 'raw_doc_no', 'ingest_batch_id', 'ingested_at']);

function repairDescription(fact: GapRepairFact) {
  return fact.code === 'missing_receipt_date' ? `订单 ${fact.orderNo} · 出库单 ${fact.shipmentNo}` : `工单 ${fact.workOrderNo}`;
}

function GapEditor({ current, seed, repairFact, onClose, onSave, pending, error, draft, onDraftChange }: {
  current?: DataGap; seed?: QualityIssue; repairFact?: GapRepairFact;
  onClose: () => void; onSave: (values: GapInput & { status?: GapStatus }) => void;
  pending: boolean; error?: string; draft?: GapDraft; onDraftChange?: (name: string, value: string) => void;
}) {
  const [kind, setKind] = useState<GapInput['gap_type']>((draft?.gap_type as GapInput['gap_type'] | undefined) ??
    current?.gap_type ?? repairFact?.code ?? (seed ? 'custom' : 'missing_receipt_date'));
  const target = seed?.field_name && seed.issue_type !== 'duplicate_document'
    && seed.field_name !== documentKeys[seed.table_name] && !traceFields.has(seed.field_name) ? seed : undefined;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const value = (name: string) => String(values.get(name) ?? '').trim();
    onSave({
      title: value('title'),
      gap_type: kind,
      affected_scope: value('affected_scope'),
      degradation_strategy: value('degradation_strategy'),
      owner_name: value('owner_name'),
      status: current ? value('status') as GapStatus : undefined,
      ...(kind === 'custom' ? { target_table: value('target_table') || null, target_field: value('target_field') || null } : {}),
    });
  }

  const dirty = draft && Object.keys(draft).length > 0;
  return <FormDrawer title={current ? '编辑数据缺口' : '登记 Data Gap'} onDismiss={pending ? undefined : onClose} dirty={dirty}>
    <form className="form-stack quality-gap-form" onSubmit={submit} onChange={onDraftChange && ((event) => {
      const field = event.target;
      if (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement || field instanceof HTMLSelectElement) {
        onDraftChange(field.name, field.value);
      }
    })}>
      <Field label="缺口标题"><input name="title" defaultValue={draft?.title ?? current?.title ?? seed?.plain_summary.slice(0, 160) ??
        (repairFact ? gapTypes[repairFact.code] : undefined)} maxLength={160} required /></Field>
      <div className="quality-form-grid">
        {current ? <Field label="处理状态">
          <select name="status" defaultValue={draft?.status ?? current.status}>
            {Object.entries(gapStatuses).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field> : <Field label="缺口类型">
          <select name="gap_type" value={kind} onChange={(event) => setKind(event.target.value as GapInput['gap_type'])}>
            {Object.entries(gapTypes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field>}
        <Field label="责任人"><input name="owner_name" defaultValue={draft?.owner_name ?? current?.owner_name} maxLength={120} required /></Field>
      </div>
      {kind === 'custom' && <div className="quality-form-grid">
        <Field label="目标原始表"><input name="target_table" defaultValue={draft?.target_table ?? current?.target_table ?? target?.table_name ?? ''} maxLength={128} /></Field>
        <Field label="目标字段"><input name="target_field" defaultValue={draft?.target_field ?? current?.target_field ?? target?.field_name ?? ''} maxLength={128} /></Field>
      </div>}
      <Field label="影响范围"><textarea name="affected_scope" defaultValue={draft?.affected_scope ?? current?.affected_scope ??
        (seed ? `${tableName(seed.table_name)} · ${seed.raw_doc_no}\n${seed.plain_summary}`.slice(0, 2000) :
          repairFact ? repairDescription(repairFact).slice(0, 2000) : '')}
        maxLength={2000} rows={2} required /></Field>
      <Field label="降级策略"><textarea name="degradation_strategy" defaultValue={draft?.degradation_strategy ?? current?.degradation_strategy}
        maxLength={2000} rows={3} required /></Field>
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending} onClick={onClose}>取消</Button>
        <Button variant="primary" type="submit" disabled={pending || (current !== undefined && dirty === false)}>
          {pending ? '正在保存…' : '保存缺口'}
        </Button>
      </div>
    </form>
  </FormDrawer>;
}

function SupplementUpload({ item, reviewedRevision, pending, file, onSelectFile, onClose, onUpload, error }: {
  reviewedRevision?: string | null;
  item: DataGap; pending: boolean; file?: File; onSelectFile: (file?: File) => void;
  onClose: () => void; onUpload: (form: FormData) => void; error?: string;
}) {
  const needsReview = item.gap_type === 'custom' && !reviewedRevision;
  return <FormDrawer title="上传补录文件" onDismiss={pending ? undefined : onClose} dirty={Boolean(file)}>
    <form className="form-stack quality-gap-form" onSubmit={(event) => {
      event.preventDefault();
      if (!file || needsReview) return;
      const form = new FormData();
      form.append('file', file);
      if (reviewedRevision) {
        form.append('supplement_target_revision', reviewedRevision);
      }
      onUpload(form);
    }}>
      <p className="quality-break">{item.title}</p>
      {item.gap_type === 'custom' && <p className="quality-break">{item.target_table && item.target_field
        ? `补录目标 ${tableName(item.target_table)} · ${item.target_field}` : '本次补录暂未绑定目标字段'}</p>}
      <p className="muted">{supplementInstructions[item.gap_type]} 请保留模板表头，单号按文本填写。</p>
      <Field label="补录文件" hint="支持 XLSX 或 UTF-8 CSV，单个文件最多 25 MB。">
        <input type="file" name="file" accept=".xlsx,.csv" required={!file} disabled={pending}
          onChange={(event) => onSelectFile(event.currentTarget.files?.[0])} />
      </Field>
      {file && <p className="quality-break">已选文件 {file.name}</p>}
      <Feedback error={needsReview ? '暂时无法核对补录目标，请刷新后重试。' : error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending} onClick={onClose}>取消</Button>
        <Button variant="primary" type="submit" disabled={pending || needsReview}>{pending ? '正在回传…' : '上传并落仓'}</Button>
      </div>
    </form>
  </FormDrawer>;
}

type Dialog = { kind: 'new' } | { kind: 'edit' | 'upload' | 'delete'; item: DataGap };

export function GapLedger({ api, transfer, ledger, refresh, onSupplemented, qualityCheckPending, permissions, issue, clearIssue,
  targeted, targetTitle, repairFact, suspended, canInteract, setCompletionPending, beginTemplate }: {
  api: Api; transfer: IngestionTransfer; ledger: { value?: DataGap[]; error?: string };
  refresh: (receipt?: GapCompletion) => void; onSupplemented?: () => void; qualityCheckPending?: boolean; permissions: GapPermissions;
  issue?: QualityIssue; clearIssue?: () => void;
  targeted?: boolean; repairFact?: GapRepairFact; suspended?: boolean; canInteract?: () => boolean;
  targetTitle?: string;
  setCompletionPending?: (pending: boolean) => void;
  beginTemplate?: () => AbortSignal;
}) {
  const { canRead, canWrite, canUpload } = permissions;
  const action = useMutation();
  const template = useMutation();
  const [dialog, setDialog] = useState<Dialog>();
  const [showActionError, setShowActionError] = useState(false);
  const [draft, setDraft] = useState<GapDraft>({});
  const [selectedFile, setSelectedFile] = useState<File>();
  const [uploadConflict, setUploadConflict] = useState<string>();
  const lastTemplate = useRef<AbortSignal>(undefined);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const close = () => {
    setShowActionError(false);
    setDraft({});
    setSelectedFile(undefined);
    setDialog(undefined);
    clearIssue?.();
  };

  function mutate<T>(operation: () => Promise<T>, message: string, options?: {
    onSaved?: () => void; receipt?: (result: T) => GapCompletion | undefined; reviewUpload?: boolean;
  }) {
    if (canInteract && !canInteract()) return;
    setShowActionError(true);
    void action.run(async () => {
      if (options?.receipt) setCompletionPending?.(true);
      let result: T;
      try {
        result = await operation();
      } catch (error) {
        if (options?.reviewUpload && mounted.current && error instanceof ApiError && error.status === 409) {
          close();
          setUploadConflict(error.message);
          refresh();
        } else if (targeted && mounted.current && error instanceof ApiError && [401, 403, 404, 409].includes(error.status)) {
          // 冲突后先撤下旧表单。只有复核仍可操作同一目标时才恢复草稿。
          if (error.status !== 409) close();
          refresh();
        }
        throw error;
      } finally {
        if (options?.receipt && mounted.current) setCompletionPending?.(false);
      }
      if (targeted && !mounted.current) return;
      close();
      refresh(targeted ? options?.receipt?.(result) : undefined);
      options?.onSaved?.();
    }, message);
  }

  function openDialog(next: Dialog) {
    if (action.pending || (canInteract && !canInteract())) return;
    setShowActionError(false);
    setUploadConflict(undefined);
    setDraft({});
    setSelectedFile(undefined);
    setDialog(next);
  }

  // 回焦核验只保留同一落点的草稿状态，表单、门户抽屉和操作均撤下。
  if (suspended) return null;
  const error = showActionError ? action.result.error : undefined;
  const dialogItem = dialog && 'item' in dialog ? (targeted ? ledger.value?.[0] : dialog.item) : undefined;
  if (targeted && dialog?.kind === 'edit' && dialogItem && dialog.item !== dialogItem) {
    // 同一目标重验后，全部字段以新回执为准，已被他人保存的草稿不能在下次回焦时复活。
    setDialog({ kind: 'edit', item: dialogItem });
    setDraft(netChanges(draft, dialogItem));
  }
  const draftProps = targeted ? {
    draft,
    onDraftChange: (name: string, value: string) => setDraft((values) => {
      const next = { ...values, [name]: value };
      return dialogItem ? netChanges(next, dialogItem) : next;
    }),
  } : undefined;
  const writeGuard = targeted ? '?require_unresolved=true' : '';
  if (targeted && dialog?.kind === 'upload' && dialogItem &&
    ((dialog.item.supplement_target_revision ?? null) !== (dialogItem.supplement_target_revision ?? null) ||
      (dialog.item.target_table ?? null) !== (dialogItem.target_table ?? null) ||
      (dialog.item.target_field ?? null) !== (dialogItem.target_field ?? null))) close();

  return <Panel title={targetTitle ?? (targeted ? 'MCP 黄灯修复目标' : 'Data Gap 与极简补录')}>
    {repairFact && <>
      <h3>{gapTypes[repairFact.code]}</h3>
      <dl className="quality-gap-facts">
        {repairFact.code === 'missing_receipt_date' ? <>
          <div><dt>销售订单</dt><dd>{repairFact.orderNo}</dd></div>
          <div><dt>出库单</dt><dd>{repairFact.shipmentNo}</dd></div>
        </> : <div><dt>合产工单</dt><dd>{repairFact.workOrderNo}</dd></div>}
      </dl>
    </>}
    {canWrite && (!targeted || repairFact) && <div className="quality-actions">
      <Button variant="primary" onClick={() => openDialog({ kind: 'new' })}><Plus size={15} aria-hidden="true" />登记 Data Gap</Button>
    </div>}
    <Feedback message={action.result.message} />
    <Feedback error={uploadConflict} />
    {!lastTemplate.current?.aborted && <Feedback {...template.result} />}
    {canRead && !repairFact && <ResourceState state={ledger}>{(items) => items.length ? <ul className="quality-gap-list">
      {items.map((item) => <li className="quality-gap-item" key={item.id}>
        <div className="quality-gap-heading">
          <div>
            <p className="muted">{gapTypes[item.gap_type]}</p>
            <h3>{item.title}</h3>
          </div>
          <span className="quality-state" data-state={item.status}>{gapStatuses[item.status]}</span>
        </div>
        <dl className="quality-gap-facts">
          <div><dt>影响范围</dt><dd>{item.affected_scope}</dd></div>
          <div><dt>降级策略</dt><dd>{item.degradation_strategy}</dd></div>
          <div><dt>责任人</dt><dd>{item.owner_name}</dd></div>
          <div><dt>已补录</dt><dd className="tabular">{countText(item.supplement_row_count)} 行</dd></div>
        </dl>
        <div className="quality-actions">
          <Button disabled={template.pending} onClick={() => {
            if (canInteract && !canInteract()) return;
            const signal = beginTemplate?.();
            lastTemplate.current = signal;
            void template.run(() => download(transfer, `/data-gaps/${item.id}/template?format=xlsx`, `极简补录模板-${item.id}.xlsx`, signal), '补录模板已导出');
          }}><Download size={15} aria-hidden="true" />下载 Excel 补录模板</Button>
          {canUpload && <Button disabled={qualityCheckPending} onClick={() => openDialog({ kind: 'upload', item })}>
            <FileUp size={15} aria-hidden="true" />上传补录
          </Button>}
          {canWrite && <>
            <Button onClick={() => openDialog({ kind: 'edit', item })}>编辑及流转</Button>
            <Button className="quality-delete" onClick={() => openDialog({ kind: 'delete', item })}>删除</Button>
          </>}
        </div>
      </li>)}
    </ul> : <p className="muted">当前工作空间暂无已登记的数据缺口。</p>}</ResourceState>}
    {canWrite && (dialog?.kind === 'new' || issue) && <GapEditor key={issue?.id ?? 'new'} seed={issue} repairFact={repairFact} {...draftProps}
      onClose={close} pending={action.pending}
      error={error} onSave={(values) => mutate(
        () => api(gaps, { method: 'POST', body: values }), '已登记数据缺口',
      )} />}
    {canWrite && dialog?.kind === 'edit' && dialogItem && <GapEditor current={dialogItem} onClose={close} {...draftProps}
      pending={action.pending} error={error} onSave={({ title, affected_scope, degradation_strategy, owner_name, status, target_table, target_field }) => {
        const fields = { title, affected_scope, degradation_strategy, owner_name, status, target_table, target_field };
        const body = targeted ? Object.fromEntries(Object.entries(fields).filter(([key, value]) =>
          Object.hasOwn(draft, key) && value !== dialogItem[key as keyof DataGap])) : fields;
        if (targeted && Object.keys(body).length === 0) return;
        mutate(() => api<DataGap>(`${gaps}/${dialogItem.id}${writeGuard}`, {
          method: 'PATCH', body,
        }), '数据缺口已更新', {
          receipt: body.status === 'RESOLVED'
            ? (result) => result?.id === dialogItem.id && result.status === 'RESOLVED' ? 'resolved' : undefined
            : undefined,
        });
      }} />}
    {canUpload && dialog?.kind === 'upload' && dialogItem && <SupplementUpload item={dialogItem}
      reviewedRevision={dialog.item.supplement_target_revision} pending={action.pending}
      file={selectedFile} onSelectFile={setSelectedFile} onClose={close} error={error} onUpload={(form) => mutate(
        () => transfer(`/data-gaps/${dialog.item.id}/supplements${writeGuard}`, form), '补录已落仓，体检结果自动刷新',
        { onSaved: onSupplemented, reviewUpload: dialog.item.gap_type === 'custom' },
      )} />}
    {canWrite && dialog?.kind === 'delete' && dialogItem && <ConfirmDialog title="删除数据缺口"
      onDismiss={action.pending ? undefined : close}>
      <p className="quality-break">确定从台账删除「{dialogItem.title}」？已落仓的补录会继续用于体检。</p>
      <Feedback error={error} />
      <div className="form-actions">
        <Button disabled={action.pending} onClick={close}>取消</Button>
        <Button variant="danger" disabled={action.pending} onClick={() => mutate(
          () => api<void>(`${gaps}/${dialogItem.id}${writeGuard}`, { method: 'DELETE' }), '数据缺口已删除', { receipt: () => 'deleted' },
        )}>确认删除</Button>
      </div>
    </ConfirmDialog>}
  </Panel>;
}
