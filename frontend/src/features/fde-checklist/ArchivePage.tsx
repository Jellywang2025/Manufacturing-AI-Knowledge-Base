import { useState } from 'react';
import { Panel } from '../../components/ui';
import { type Archive, fdePaths, useFdeResource } from './api';
import { AttachmentList, NoteTimeline } from './ArchiveRecords';
import { ArchiveBoundary, FdeResourceState, NoWorkspace, type FdePageProps } from './shared';
import { AttachmentTransferAction } from './TransferAttachment';

export function ArchivePage({ api, transfer, workspace }: FdePageProps) {
  return <div className="page-stack fde-page">
    <div className="page-heading"><h1>内部过程档案</h1>{workspace && <p>{workspace.name}</p>}</div>
    <ArchiveBoundary />
    {workspace ? <WorkspaceArchive api={api} transfer={transfer} /> : <NoWorkspace />}
  </div>;
}

function WorkspaceArchive({ api, transfer }: Omit<FdePageProps, 'workspace'>) {
  const [revision, setRevision] = useState(0);
  const archive = useFdeResource<Archive>(api, fdePaths.archive, revision);
  return <FdeResourceState data={archive} retry={() => setRevision((value) => value + 1)}>
    {({ notes, attachments }) => <div className="fde-archive-grid">
      <Panel title={`过程备注 · ${notes.length} 条`}><NoteTimeline notes={notes} acrossItems /></Panel>
      <Panel title={`过程附件 · ${attachments.length} 份`}>
        <AttachmentList attachments={attachments} transfer={transfer} acrossItems
          actions={(attachment) => <AttachmentTransferAction api={api} attachment={attachment} />} />
      </Panel>
    </div>}
  </FdeResourceState>;
}
