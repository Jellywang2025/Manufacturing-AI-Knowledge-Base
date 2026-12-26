import { Download, FileUp, Plus } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { ConfirmDialog, FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation } from '../../../lib/use-resource';
import type { IngestionTransfer } from '../extract-and-load/api';
import {
  countText, download, gaps, gapStatuses, gapTypes, type DataGap, type GapInput, type GapStatus,
} from './api';

type Permissions = { canRead: boolean; canWrite: boolean; canUpload: boolean };

const supplementInstructions = {
  missing_receipt_date: '填写发货单号、客户签收日期，备注选填。',
  missing_production_allocation: '填写工单号、销售订单号与该订单从该工单获得的累计实际分货数量，备注选填。',
  custom: '填写原始单号与需补录的信息，备注选填。',
};

function GapEditor({ current, onClose, onSave, pending, error }: {
  current?: DataGap; onClose: () => void; onSave: (values: GapInput & { status?: GapStatus }) => void;
  pending: boolean; error?: string;
}) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const value = (name: string) => String(values.get(name) ?? '').trim();
    onSave({
      title: value('title'),
      gap_type: current?.gap_type ?? value('gap_type') as GapInput['gap_type'],
      affected_scope: value('affected_scope'),
      degradation_strategy: value('degradation_strategy'),
      owner_name: value('owner_name'),
      status: current ? value('status') as GapStatus : undefined,
    });
  }

  return <FormDrawer title={current ? '编辑数据缺口' : '登记 Data Gap'} onDismiss={pending ? undefined : onClose}>
    <form className="form-stack quality-gap-form" onSubmit={submit}>
      <Field label="缺口标题"><input name="title" defaultValue={current?.title} maxLength={160} required /></Field>
      <div className="quality-form-grid">
        {current ? <Field label="处理状态">
          <select name="status" defaultValue={current.status}>
            {Object.entries(gapStatuses).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field> : <Field label="缺口类型">
          <select name="gap_type">
            {Object.entries(gapTypes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field>}
        <Field label="责任人"><input name="owner_name" defaultValue={current?.owner_name} maxLength={120} required /></Field>
      </div>
      <Field label="影响范围"><textarea name="affected_scope" defaultValue={current?.affected_scope}
        maxLength={2000} rows={2} required /></Field>
      <Field label="降级策略"><textarea name="degradation_strategy" defaultValue={current?.degradation_strategy}
        maxLength={2000} rows={3} required /></Field>
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending} onClick={onClose}>取消</Button>
        <Button variant="primary" type="submit" disabled={pending}>{pending ? '正在保存…' : '保存缺口'}</Button>
      </div>
    </form>
  </FormDrawer>;
}

function SupplementUpload({ item, pending, onClose, onUpload, error }: {
  item: DataGap; pending: boolean; onClose: () => void; onUpload: (form: FormData) => void; error?: string;
}) {
  return <FormDrawer title="上传补录文件" onDismiss={pending ? undefined : onClose}>
    <form className="form-stack quality-gap-form" onSubmit={(event) => {
      event.preventDefault();
      onUpload(new FormData(event.currentTarget));
    }}>
      <p className="quality-break">{item.title}</p>
      <p className="muted">{supplementInstructions[item.gap_type]} 请保留模板表头，单号按文本填写。</p>
      <Field label="补录文件" hint="支持 XLSX 或 UTF-8 CSV，单个文件最多 25 MB。">
        <input type="file" name="file" accept=".xlsx,.csv" required />
      </Field>
      <Feedback error={error} />
      <div className="form-actions">
        <Button data-drawer-dismiss disabled={pending} onClick={onClose}>取消</Button>
        <Button variant="primary" type="submit" disabled={pending}>{pending ? '正在回传…' : '上传并落仓'}</Button>
      </div>
    </form>
  </FormDrawer>;
}

type Dialog = { kind: 'new' } | { kind: 'edit' | 'upload' | 'delete'; item: DataGap };

export function GapLedger({ api, transfer, ledger, refresh, onSupplemented, qualityCheckPending, permissions }: {
  api: Api; transfer: IngestionTransfer; ledger: { value?: DataGap[]; error?: string };
  refresh: () => void; onSupplemented: () => void; qualityCheckPending: boolean; permissions: Permissions;
}) {
  const { canRead, canWrite, canUpload } = permissions;
  const action = useMutation();
  const template = useMutation();
  const [dialog, setDialog] = useState<Dialog>();
  const [showActionError, setShowActionError] = useState(false);

  function mutate(operation: () => Promise<unknown>, message: string, onSaved?: () => void) {
    setShowActionError(true);
    void action.run(async () => {
      await operation();
      setDialog(undefined);
      refresh();
      onSaved?.();
    }, message);
  }

  function openDialog(next: Dialog) {
    setShowActionError(false);
    setDialog(next);
  }

  const error = showActionError ? action.result.error : undefined;

  return <Panel title="Data Gap 与极简补录">
    {canWrite && <div className="quality-actions">
      <Button variant="primary" onClick={() => openDialog({ kind: 'new' })}><Plus size={15} aria-hidden="true" />登记 Data Gap</Button>
    </div>}
    <Feedback message={action.result.message} />
    <Feedback {...template.result} />
    {canRead && <ResourceState state={ledger}>{(items) => items.length ? <ul className="quality-gap-list">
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
            void template.run(() => download(transfer, `/data-gaps/${item.id}/template?format=xlsx`, `极简补录模板-${item.id}.xlsx`), '补录模板已导出');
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
    {dialog?.kind === 'new' && <GapEditor onClose={() => setDialog(undefined)} pending={action.pending}
      error={error} onSave={(values) => mutate(
        () => api(gaps, { method: 'POST', body: values }), '已登记数据缺口',
      )} />}
    {dialog?.kind === 'edit' && <GapEditor current={dialog.item} onClose={() => setDialog(undefined)}
      pending={action.pending} error={error} onSave={({ title, affected_scope, degradation_strategy, owner_name, status }) => {
        mutate(() => api(`${gaps}/${dialog.item.id}`, {
          method: 'PATCH', body: { title, affected_scope, degradation_strategy, owner_name, status },
        }), '数据缺口已更新');
      }} />}
    {dialog?.kind === 'upload' && <SupplementUpload item={dialog.item} pending={action.pending}
      onClose={() => setDialog(undefined)} error={error} onUpload={(form) => mutate(
        () => transfer(`/data-gaps/${dialog.item.id}/supplements`, form), '补录已落仓，体检结果自动刷新', onSupplemented,
      )} />}
    {dialog?.kind === 'delete' && <ConfirmDialog title="删除数据缺口"
      onDismiss={action.pending ? undefined : () => setDialog(undefined)}>
      <p className="quality-break">确定从台账删除「{dialog.item.title}」？已落仓的补录会继续用于体检。</p>
      <Feedback error={error} />
      <div className="form-actions">
        <Button disabled={action.pending} onClick={() => setDialog(undefined)}>取消</Button>
        <Button variant="danger" disabled={action.pending} onClick={() => mutate(
          () => api(`${gaps}/${dialog.item.id}`, { method: 'DELETE' }), '数据缺口已删除',
        )}>确认删除</Button>
      </div>
    </ConfirmDialog>}
  </Panel>;
}
