import { useCallback, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Panel } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { controlledPreviewPage, type LibraryTransfer } from '../library/api';
import { OriginalPage } from '../review/OriginalPage';
import { contractQuery, type ContractDocument } from './api';
import { ContractIdentity, ContractSearch } from './ContractSearch';
import './contracts.css';
import '../review/review.css';

const unavailableRecord = '当前无法查看已关联的合同记录。';

export function ContractLedger({ api, transfer, hasWorkspace }: {
  api: Api; transfer: LibraryTransfer; hasWorkspace: boolean;
}) {
  const [search, setSearch] = useSearchParams();
  const number = search.get('contract_no')?.trim() ?? '';
  const recordId = search.get('record_id');
  return <div className="page-stack">
    <div className="page-heading"><h1>合同台账</h1></div>
    {hasWorkspace ? <ContractLookup key={JSON.stringify([number, recordId])} api={api} transfer={transfer}
      number={number} recordId={recordId} onQuery={(value) => setSearch(contractQuery(value), { replace: true })} />
      : <section className="panel empty-panel">请先选择企业工作空间。</section>}
  </div>;
}

function ContractLookup({ api, transfer, number, recordId, onQuery }: {
  api: Api; transfer: LibraryTransfer; number: string; recordId: string | null; onQuery: (number: string) => void;
}) {
  const [document, setDocument] = useState<{ file: ContractDocument; page: number }>();
  const [error, setError] = useState<string>();
  const [revision, setRevision] = useState(0);
  const denied = useCallback((message: string) => {
    setDocument(undefined);
    setError(message);
    setRevision((value) => value + 1);
  }, []);

  function close() { setDocument(undefined); }

  return <Panel title="查找合同">
    <Feedback error={error} />
    <ContractSearch key={revision} api={api} initialNumber={number}
      emptyMessage={recordId !== null ? unavailableRecord : undefined}
      onSearch={() => { close(); setError(undefined); }}
      onQuery={(value) => {
        if (value === number && recordId === null) setRevision((previous) => previous + 1);
        else onQuery(value);
      }}>{(records) => {
      const visible = recordId === null ? records : records.filter((record) =>
        String(record.id) === recordId && record.contract_no === number);
      if (recordId !== null && visible.length !== 1) return <p className="muted">{unavailableRecord}</p>;
      return <ul className="contract-records">
        {visible.map((record) => <li key={record.id}>
          <ContractIdentity record={record} />
          {record.documents.length ? <ul className="contract-documents">{record.documents.map((file) => {
            const page = controlledPreviewPage(file.id, file.preview_url);
            return <li key={file.id}>
              <span>{file.filename}</span>
              {page === undefined ? <span className="muted">仅能看到文件名</span>
                : <Button aria-label={`查看原件 ${file.filename}`} onClick={() => {
                  setError(undefined);
                  setDocument({ file, page });
                }}>查看原件</Button>}
            </li>;
          })}</ul> : <p className="muted">暂无可见关联原件。</p>}
        </li>)}
      </ul>;
    }}</ContractSearch>
    {document && <WorkbenchDrawer size="compare" title="合同原件" className="contract-original" onDismiss={close}>
      <OriginalPage documentId={document.file.id} filename={document.file.filename} initialPage={document.page}
        transfer={transfer} evidence={[]} context={[]} onAccessLost={denied} />
      <div className="form-actions"><Button onClick={close} aria-label="关闭合同原件">关闭</Button></div>
    </WorkbenchDrawer>}
  </Panel>;
}
