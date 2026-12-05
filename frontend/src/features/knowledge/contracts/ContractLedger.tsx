import { useCallback, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Button, Feedback, Modal, Panel } from '../../../components/ui';
import type { Api } from '../../../lib/api';
import { controlledPreviewPage, type LibraryTransfer } from '../library/api';
import { OriginalPage } from '../review/OriginalPage';
import type { ContractDocument } from './api';
import { ContractIdentity, ContractSearch } from './ContractSearch';
import './contracts.css';
import '../review/review.css';

export function ContractLedger({ api, transfer, hasWorkspace }: {
  api: Api; transfer: LibraryTransfer; hasWorkspace: boolean;
}) {
  const [search] = useSearchParams();
  const number = search.get('contract_no') ?? '';
  return <div className="page-stack">
    <div className="page-heading"><h1>合同台账</h1></div>
    {hasWorkspace ? <ContractLookup key={number} api={api} transfer={transfer} number={number} />
      : <section className="panel empty-panel">请先选择企业工作空间。</section>}
  </div>;
}

function ContractLookup({ api, transfer, number }: { api: Api; transfer: LibraryTransfer; number: string }) {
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
    <ContractSearch api={api} initialNumber={number} revision={revision} onSearch={() => {
      close();
      setError(undefined);
    }}>{(records) => <ul className="contract-records">
      {records.map((record) => <li key={record.id}>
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
    </ul>}</ContractSearch>
    {document && <Modal title="合同原件" className="contract-original" onDismiss={close}>
      <OriginalPage documentId={document.file.id} filename={document.file.filename} initialPage={document.page}
        transfer={transfer} evidence={[]} context={[]} onAccessLost={denied} />
      <div className="form-actions"><Button onClick={close} aria-label="关闭合同原件">关闭</Button></div>
    </Modal>}
  </Panel>;
}
