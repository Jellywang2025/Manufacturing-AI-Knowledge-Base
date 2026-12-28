import { useQuery } from '@tanstack/react-query';
import { FileUp } from 'lucide-react';
import { useId, useRef, useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Panel } from '../../../components/Controls';
import { useMutation } from '../../../lib/use-resource';
import { ApiError, errorMessage } from '../../../lib/api';
import { formText, landedMessage, type Batch, type IngestionTransfer, type UploadPreview } from './api';

export function TargetFields({ columns, selectedColumn, onColumn }: {
  columns?: string[]; selectedColumn?: string; onColumn?: (column: string) => void;
} = {}) {
  return <>
    <Field label="目标原始表" hint="以 raw_ 开头，例如 raw_sales_orders。">
      <input name="target_table" required maxLength={128} />
    </Field>
    <Field label="单号列" hint="留空时按表头识别。没有单号的行仍会保留。">
      {columns ? <select name="doc_no_column" value={selectedColumn ?? ''} onChange={(event) => onColumn?.(event.target.value)}>
        <option value="">按表头识别</option>{columns.map((column) => <option value={column} key={column}>{column}</option>)}
      </select> : <input name="doc_no_column" maxLength={128} placeholder="sales_order_no" />}
    </Field>
  </>;
}

export function Upload({ transfer, refreshBatches }: { transfer: IngestionTransfer; refreshBatches: () => void }) {
  const upload = useMutation();
  const [result, setResult] = useState<Batch>();
  const [selected, setSelected] = useState<{ file: File; revision: number }>();
  const [sheet, setSheet] = useState('');
  const [column, setColumn] = useState('');
  const id = useId();
  const sequence = useRef(0);
  const formRef = useRef<HTMLFormElement>(null);
  const preview = useQuery({
    queryKey: ['ingestion-upload-preview', id, selected?.revision], enabled: selected !== undefined,
    queryFn: async ({ signal }) => {
      const form = new FormData();
      form.set('file', selected!.file);
      const response = await transfer('/uploads/preview', form, signal);
      const data: UploadPreview = await response.json();
      signal.throwIfAborted();
      return data;
    },
  });
  const sheets = preview.data?.sheets ?? [];
  const previewError = preview.error;
  const canRetryPreview = previewError && (!(previewError instanceof ApiError)
    || previewError.status >= 500 || [408, 429].includes(previewError.status));
  const isXlsx = selected?.file.name.toLowerCase().endsWith('.xlsx');
  const columns = Array.from(new Set(sheets.filter((entry) => !sheet || entry.sheet_name === sheet)
    .flatMap((entry) => entry.columns.filter((name) => name.length <= 128))));

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected || !preview.data || preview.error) return;
    const form = new FormData(event.currentTarget);
    form.set('file', selected.file);
    for (const name of ['sheet_name', 'doc_no_column']) {
      const value = formText(form, name);
      if (value) form.set(name, value);
      else form.delete(name);
    }
    setResult(undefined);
    void upload.run(async () => {
      try {
        const response = await transfer('/uploads', form);
        setResult(await response.json() as Batch);
        formRef.current?.reset();
        setSelected(undefined);
        setSheet('');
        setColumn('');
      } finally {
        refreshBatches();
      }
    }, '');
  }

  return <Panel title="Excel / CSV 上传落仓">
    <form ref={formRef} className="form-stack" onSubmit={submit}>
      <div className="ingestion-fields">
        <Field label="选择文件" hint="支持 XLSX 和 UTF-8 CSV，文件大小上限 25 MB。">
          <input name="file" type="file" accept=".xlsx,.csv" required disabled={upload.pending} onChange={(event) => {
            const file = event.target.files?.[0];
            setSelected(file ? { file, revision: ++sequence.current } : undefined);
            setSheet('');
            setColumn('');
            setResult(undefined);
          }} />
        </Field>
        <Field label="来源系统"><input name="source_system" placeholder="例如 ERP" required maxLength={120} /></Field>
        {isXlsx && preview.data && <Field label="工作表名称" hint="选择一个工作表，或按列名合并全部工作表。">
          <select name="sheet_name" value={sheet} onChange={(event) => { setSheet(event.target.value); setColumn(''); }}>
            <option value="">全部工作表</option>
            {sheets.map((entry) => entry.sheet_name && <option key={entry.sheet_name} value={entry.sheet_name}>{entry.sheet_name}</option>)}
          </select>
        </Field>}
        <TargetFields columns={columns} selectedColumn={column} onColumn={setColumn} />
      </div>
      {selected && preview.isFetching && <p role="status">正在读取工作表与首行列名…</p>}
      {previewError && <Feedback error={errorMessage(previewError)} />}
      {canRetryPreview && <Button disabled={preview.isFetching} onClick={() => void preview.refetch()}>
        重新读取工作表
      </Button>}
      <div className="form-actions"><Button variant="primary" type="submit" disabled={upload.pending || !preview.data || Boolean(preview.error)}>
        <FileUp size={15} aria-hidden="true" />{upload.pending ? '正在上传并落仓…' : '上传并落仓'}
      </Button></div>
    </form>
    <Feedback error={upload.result.error} message={result ? landedMessage(result) : undefined} />
  </Panel>;
}
