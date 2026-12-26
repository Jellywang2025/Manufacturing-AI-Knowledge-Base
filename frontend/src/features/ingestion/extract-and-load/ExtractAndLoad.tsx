import { useMemo, useState } from 'react';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { Button } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import type { Profile, Workspace } from '../../system/types';
import { createIngestionTransfer } from './api';
import { Catalog } from './Catalog';
import { Sources } from './Sources';
import { Upload } from './Upload';

export function ExtractAndLoad({ api, profile, workspace, token, logout, signal }: {
  api: Api; profile: Profile; workspace?: Workspace; token: string; logout: () => void; signal?: AbortSignal;
}) {
  const [search, update] = useOptionalSearch();
  const section = search.get('section');
  const [batchRevision, setBatchRevision] = useState(0);
  const workspaceId = workspace?.id;
  const transfer = useMemo(() => workspaceId === undefined ? undefined : createIngestionTransfer(token, workspaceId, logout, signal),
    [workspaceId, token, logout, signal]);
  const allows = (permission: string) => profile.is_fde_admin || profile.permissions.includes(permission);
  const read = allows('ingestion:read');
  const upload = allows('ingestion:upload');
  const configure = allows('ingestion:datasource:create');
  const sync = allows('ingestion:datasource:sync');
  const sections = [
    { id: 'cde', label: '取数清单', visible: read },
    { id: 'upload', label: '文件上传', visible: upload },
    { id: 'sources', label: '只读同步与批次', visible: read || configure || sync },
  ].filter((item) => item.visible);
  const current = sections.find((item) => item.id === section)?.id ?? sections[0]?.id;
  const refreshBatches = () => setBatchRevision((value) => value + 1);

  return <div className="page-stack ingestion-page">
    <div className="page-heading"><h1>数据源与落仓</h1></div>
    {!transfer || !current ? <section className="panel empty-panel" role="status">
      {transfer ? '当前账号没有数据源与落仓权限。' : '请选择企业工作空间后开始取数和落仓。'}
    </section>
      : <>
        <nav className="section-nav" aria-label="数据源与落仓功能">
          {sections.map((item) => <Button key={item.id} aria-pressed={current === item.id} onClick={() => update('section', item.id)}>{item.label}</Button>)}
        </nav>
        {current === 'cde' && <Catalog api={api} transfer={transfer} />}
        {current === 'upload' && <Upload transfer={transfer} refreshBatches={refreshBatches} />}
        {current === 'sources' && <Sources api={api} read={read} configure={configure} sync={sync} revision={batchRevision} refreshBatches={refreshBatches} />}
      </>}
  </div>;
}
