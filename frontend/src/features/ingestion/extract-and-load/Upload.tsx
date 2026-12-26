import { FileUp } from 'lucide-react';
import { useRef, useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Panel } from '../../../components/Controls';
import { useMutation } from '../../../lib/use-resource';
import { formText, landedMessage, type Batch, type IngestionTransfer } from './api';

export function TargetFields() {
  return <>
    <Field label="目标原始表" hint="以 raw_ 开头，例如 raw_sales_orders。">
      <input name="target_table" required maxLength={128} />
    </Field>
    <Field label="单号列" hint="留空时按表头识别。没有单号的行仍会保留。">
      <input name="doc_no_column" maxLength={128} placeholder="sales_order_no" />
    </Field>
  </>;
}

export function Upload({ transfer, refreshBatches }: { transfer: IngestionTransfer; refreshBatches: () => void }) {
  const upload = useMutation();
  const [result, setResult] = useState<Batch>();
  const [selectedFile, setSelectedFile] = useState<File>();
  const isXlsx = selectedFile?.name.toLowerCase().endsWith('.xlsx');
  const formRef = useRef<HTMLFormElement>(null);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedFile) return;
    const form = new FormData(event.currentTarget);
    form.set('file', selectedFile);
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
        setSelectedFile(undefined);
      } finally {
        refreshBatches();
      }
    }, '');
  }

  return <Panel title="Excel / CSV 上传落仓">
    <form ref={formRef} className="form-stack" onSubmit={submit}>
      <div className="ingestion-fields">
        <Field label="选择文件" hint="支持 XLSX 和 UTF-8 CSV，文件大小上限 25 MB。">
          <input name="file" type="file" accept=".xlsx,.csv" required onChange={(event) => setSelectedFile(event.target.files?.[0])} />
        </Field>
        <Field label="来源系统"><input name="source_system" placeholder="例如 ERP" required maxLength={120} /></Field>
        <TargetFields />
        {isXlsx && <Field label="工作表名称" hint="填写时只导入指定工作表。留空时合并所有工作表，按列名对齐。">
          <input name="sheet_name" maxLength={31} />
        </Field>}
      </div>
      <div className="form-actions"><Button variant="primary" type="submit" disabled={upload.pending}>
        <FileUp size={15} aria-hidden="true" />{upload.pending ? '正在上传并落仓…' : '上传并落仓'}
      </Button></div>
    </form>
    <Feedback error={upload.result.error} message={result ? landedMessage(result) : undefined} />
  </Panel>;
}
