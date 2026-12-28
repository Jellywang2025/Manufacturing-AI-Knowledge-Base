import { Copy, Download } from 'lucide-react';
import { useId, useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { IngestionTransfer } from '../extract-and-load/api';
import { download, quality, tableName, type FileFormat, type Reconciliation } from './api';

function ReconciliationQuestion({ item, api, canConfirm }: {
  item: Reconciliation; api: Api; canConfirm: boolean;
}) {
  const [saved, setSaved] = useState(item);
  const [choice, setChoice] = useState(item.selected_option ?? '');
  const [note, setNote] = useState(item.business_note ?? '');
  const radioGroup = useId();
  const save = useMutation();

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void save.run(async () => {
      const result = await api<Reconciliation>(`${quality}/reconciliation/${item.id}`, {
        method: 'PATCH', body: { selected_option: choice, business_note: note.trim() },
      });
      setSaved(result);
    }, '核对结果已保存');
  }

  return <form className="quality-question" onSubmit={submit}>
    <div className="quality-question-meta">
      <span>{tableName(saved.table_name)} · <code className="quality-doc tabular">{saved.raw_doc_no}</code></span>
      <span className="quality-state" data-state={saved.status}>{saved.status === 'CONFIRMED' ? '已确认' : '待确认'}</span>
    </div>
    {canConfirm ? <>
      <fieldset disabled={save.pending}>
        <legend>{saved.question}</legend>
        <div className="quality-options">
          {saved.options.map((option) => <label key={option}>
            <input type="radio" name={radioGroup} value={option} checked={choice === option}
              onChange={() => setChoice(option)} />{option}
          </label>)}
        </div>
      </fieldset>
      <Field label="经办人说明（选填）"><textarea value={note} rows={2} maxLength={2000} disabled={save.pending}
        onChange={(event) => setNote(event.target.value)} /></Field>
      <div className="form-actions"><Button type="submit" disabled={!choice || save.pending}>
        {save.pending ? '正在保存…' : '保存确认'}
      </Button></div>
    </> : <>
      <h3>{saved.question}</h3>
      <ul className="quality-read-options">{saved.options.map((option) =>
        <li key={option}>{option === saved.selected_option ? '已选 · ' : ''}{option}</li>,
      )}</ul>
      {saved.business_note && <p>{saved.business_note}</p>}
    </>}
    <Feedback {...save.result} />
  </form>;
}

async function copyQuestions(items: Reconciliation[]) {
  const text = items.map((item) => [
    `${tableName(item.table_name)} · ${item.raw_doc_no}`,
    item.question,
    ...item.options.map((option, index) => `${index + 1}. ${option}`),
  ].join('\n')).join('\n\n');
  if (navigator.clipboard) {
    await navigator.clipboard.writeText(text).catch(() => {
      throw new ApiError(400, '未能复制到剪贴板，可导出核对单。');
    });
    return;
  }
  // 企业内网通过 HTTP 访问时，使用当前点击事件中的文本选区复制。
  const active = document.activeElement;
  const buffer = document.createElement('textarea');
  buffer.className = 'quality-copy-buffer';
  buffer.tabIndex = -1;
  buffer.readOnly = true;
  buffer.value = text;
  document.body.append(buffer);
  try {
    buffer.select();
    if (!document.execCommand('copy')) throw new Error();
  } catch {
    throw new ApiError(400, '未能复制到剪贴板，可导出核对单。');
  } finally {
    buffer.remove();
    if (active instanceof HTMLElement) active.focus({ preventScroll: true });
  }
}

export function ReconciliationPanel({ api, transfer, runId, canRead, canConfirm, canExport }: {
  api: Api; transfer: IngestionTransfer; runId?: number;
  canRead: boolean; canConfirm: boolean; canExport: boolean;
}) {
  const query = runId ? `?run_id=${runId}` : '';
  const items = useResource<Reconciliation[]>(api, canRead ? `${quality}/reconciliation${query}` : null);
  const action = useMutation();

  function exportItems(format: FileFormat) {
    const filter = runId ? `&run_id=${runId}` : '';
    void action.run(
      () => download(transfer, `/quality/reconciliation/export?format=${format}${filter}`, `白话核对单.${format}`),
      '核对单已导出',
    );
  }

  return <Panel title="经办人核对">
    <div className="quality-actions">
      {!!items.value?.length && <Button disabled={action.pending} onClick={() => {
        if (items.value) void action.run(() => copyQuestions(items.value!), '已复制，可发给经办人');
      }}><Copy size={15} aria-hidden="true" />复制给经办人</Button>}
      {canExport && (items.value?.length || !canRead) ? <>
        <Button disabled={action.pending} onClick={() => exportItems('csv')}><Download size={15} aria-hidden="true" />导出 CSV</Button>
        <Button disabled={action.pending} onClick={() => exportItems('xlsx')}><Download size={15} aria-hidden="true" />导出 XLSX</Button>
      </> : null}
    </div>
    <Feedback {...action.result} />
    {canRead && <ResourceState state={items}>{(current) => current.length
      ? <div className="quality-questions">{current.map((item) =>
        <ReconciliationQuestion key={item.id} item={item} api={api} canConfirm={canConfirm} />,
      )}</div>
      : <p className="muted">当前没有需要经办人核对的异常。</p>
    }</ResourceState>}
  </Panel>;
}
