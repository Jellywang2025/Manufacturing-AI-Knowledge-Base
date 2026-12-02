import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Panel } from '../../components/ui';
import type { Workspace } from '../system/types';
import type { Api } from '../../lib/api';
import { type Archive, type AttachmentTransfer, fdePaths, useFdeResource } from './api';
import { AttachmentList, NoteTimeline } from './ArchiveRecords';
import { ArchiveBoundary, FdeResourceState } from './shared';

export type FdePageProps = { api: Api; transfer: AttachmentTransfer; workspace?: Workspace };

export function ArchivePage({ api, transfer, workspace }: FdePageProps) {
  return <div className="page-stack fde-page">
    <div className="page-heading"><h1>内部过程档案</h1>{workspace && <p>{workspace.name}</p>}</div>
    <ArchiveBoundary />
    {workspace ? <WorkspaceArchive api={api} transfer={transfer} /> : <NoWorkspace />}
  </div>;
}

export function NoWorkspace() {
  return <section className="panel empty-panel fde-empty">
    <p>建立企业工作空间后即可开始记录入企过程。</p>
    <Link className="button button-default" to="/system/organization">前往组织与权限</Link>
  </section>;
}

function WorkspaceArchive({ api, transfer }: Omit<FdePageProps, 'workspace'>) {
  const [revision, setRevision] = useState(0);
  const archive = useFdeResource<Archive>(api, fdePaths.archive, revision);
  return <FdeResourceState data={archive} retry={() => setRevision((value) => value + 1)}>
    {({ notes, attachments }) => <div className="fde-archive-grid">
      <Panel title={`过程备注 · ${notes.length} 条`}><NoteTimeline notes={notes} acrossItems /></Panel>
      <Panel title={`过程附件 · ${attachments.length} 份`}>
        <AttachmentList attachments={attachments} transfer={transfer} acrossItems />
      </Panel>
    </div>}
  </FdeResourceState>;
}
