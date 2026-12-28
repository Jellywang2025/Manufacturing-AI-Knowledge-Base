import { useCallback, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field, Panel } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { usePagedResource } from '../../../lib/use-resource';
import { paths } from '../../../routes/registry';
import { controlledPreviewPage, type LibraryTransfer } from '../library/api';
import { OriginalPage } from '../review/OriginalPage';
import type { ContractRecord } from './api';
import { ContractIdentity } from './ContractSearch';
import './contracts.css';
import '../review/review.css';

const unavailableRecord = '当前无法查看已关联的合同记录。';

export function ContractLedger({ api, transfer, workspaceId }: {
  api: Api; transfer: LibraryTransfer; workspaceId?: number;
}) {
  const [search] = useSearchParams();
  const key = ['contract_no', 'record_id', 'customer_name'].map((name) => search.get(name));
  const target = search.get('workspace');
  return <div className="page-stack">
    <div className="page-heading"><h1>合同台账</h1></div>
    {target !== null && String(workspaceId) !== target ? <Feedback error={unavailableRecord} />
      : workspaceId !== undefined ? <ContractLookup key={JSON.stringify(key)} api={api} transfer={transfer} />
      : <section className="panel empty-panel">请先选择企业工作空间。</section>}
  </div>;
}

function ContractLookup({ api, transfer }: { api: Api; transfer: LibraryTransfer }) {
  const [search, setSearch] = useSearchParams();
  const number = search.get('contract_no')?.trim() ?? '';
  const recordId = search.get('record_id');
  const keyword = search.get('q')?.slice(0, 120) ?? '';
  const customer = search.get('customer_name')?.slice(0, 160) ?? '';
  const size = [20, 50, 100].find((item) => item === Number(search.get('size'))) ?? 20;
  const requestedPage = Number(search.get('page'));
  const page = Number.isInteger(requestedPage) && requestedPage > 0 && requestedPage <= 20_000_000 ? requestedPage : 1;
  const [picked, setPicked] = useState<{ recordId: string; fileId: number }>();
  const [dismissed, setDismissed] = useState(false);
  const [error, setError] = useState<string>();
  const [revision, setRevision] = useState(0);

  const query = new URLSearchParams({ limit: String(size), offset: String(recordId === null ? (page - 1) * size : 0) });
  if (number) query.set('contract_no', number);
  if (recordId !== null) query.set('record_id', recordId);
  else {
    if (keyword.trim()) query.set('q', keyword.trim());
    if (customer.trim()) query.set('customer_name', customer.trim());
  }
  const contracts = usePagedResource<ContractRecord>(api, `/knowledge/contracts?${query}`, revision);
  const rows = contracts.error ? [] : contracts.value?.items ?? [];
  const exact = recordId !== null ? rows.filter((row) => String(row.id) === recordId && (!number || row.contract_no === number)) : [];
  const exactMatch = exact.length === 1 && contracts.value?.total === 1 ? exact[0] : undefined;
  const visible = recordId === null ? rows : exactMatch ? [exactMatch] : [];
  const manuallyPicked = visible.find((row) => String(row.id) === picked?.recordId)?.documents.find((file) => file.id === picked?.fileId);
  const linked = number && !dismissed && !error && search.get('preview') === '1' && exactMatch?.documents.length === 1
    ? exactMatch.documents[0] : undefined;
  const file = manuallyPicked ?? linked;
  const originalPage = file && controlledPreviewPage(file.id, file.preview_url);

  function update(values: Record<string, string | null>) {
    const next = new URLSearchParams(search);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(key, value);
      else next.delete(key);
    }
    setSearch(next, { replace: true });
  }

  const denied = useCallback((message: string) => {
    setDismissed(true);
    setPicked(undefined);
    setError(message);
    setRevision((value) => value + 1);
  }, []);

  function close() {
    setDismissed(true);
    setPicked(undefined);
    if (search.has('preview')) update({ preview: null });
  }

  return <Panel title="查找合同">
    <form className="contract-search-fields" onSubmit={(event) => {
      event.preventDefault();
      const values = new FormData(event.currentTarget);
      setError(undefined);
      setDismissed(true);
      setPicked(undefined);
      update({ contract_no: String(values.get('number') ?? '').trim(), customer_name: String(values.get('customer') ?? '').trim(),
        record_id: null, preview: null, page: null });
      setRevision((value) => value + 1);
    }}>
      <Field label="合同号"><input name="number" type="search" defaultValue={number} maxLength={120} /></Field>
      <Field label="客户名称"><input name="customer" type="search" defaultValue={customer} maxLength={160} /></Field>
      <Button type="submit" variant="primary">查询合同</Button>
    </form>
    <Feedback error={error ?? contracts.error} />
    {recordId !== null && !contracts.pending && !contracts.error && !exactMatch && <p>{unavailableRecord}</p>}
    <BusinessTable id="contracts" rowKey={(row) => String(row.id)} rows={visible} loading={contracts.pending}
      empty="未找到可查看的已生效合同记录" onRefresh={() => setRevision((value) => value + 1)}
      remote={{ total: recordId === null && !contracts.error ? contracts.value?.total ?? 0 : visible.length,
        page: recordId === null ? page : 1, size, keyword, fixedSize: recordId !== null,
        onPage: (next, nextSize) => update({ page: String(next), size: String(nextSize) }),
        onKeyword: recordId === null ? (q) => update({ q, page: null }) : undefined }}
      columns={[
        { title: '合同记录', dataIndex: 'contract_no', render: (_, row) => <ContractIdentity record={row} /> },
        { title: '关联原件', key: 'originals', render: (_, row) => row.documents.length > 0 ? <ul className="contract-documents">
          {row.documents.map((item) => <li key={item.id}>
            <span>{item.filename}</span>
            {controlledPreviewPage(item.id, item.preview_url) === undefined ? <span className="muted">仅能看到文件名</span>
              : <Button aria-label={`查看原件 ${item.filename}`} onClick={() => {
                setError(undefined);
                setPicked({ recordId: String(row.id), fileId: item.id });
              }}>查看原件</Button>}
          </li>)}
        </ul> : <p className="muted">暂无可见关联原件。</p> },
      ]} />
    {recordId === null && contracts.value?.total === 0 && !number && !customer && !keyword &&
      <Link to={paths.dataMapping}>查看对象映射</Link>}
    {file && originalPage !== undefined && <WorkbenchDrawer size="compare" title="合同原件" className="contract-original" onDismiss={close}>
      <OriginalPage key={file.id} documentId={file.id} filename={file.filename} initialPage={originalPage}
        transfer={transfer} evidence={[]} context={[]} onAccessLost={denied} />
      <div className="form-actions"><Button onClick={close} aria-label="关闭合同原件">关闭</Button></div>
    </WorkbenchDrawer>}
  </Panel>;
}
