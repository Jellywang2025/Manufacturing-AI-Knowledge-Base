import { Select } from 'antd';
import { useState } from 'react';
import { QuickSearch } from '../components/quick-search/QuickSearch';
import type { PageContext } from '../routes/page';
import { FdeWorkspaceManagement } from './FdeWorkspaceManagement';

type WorkspacePickerProps = { context: PageContext; onChange: (id: number) => void };

export function WorkspacePicker(props: WorkspacePickerProps) {
  const { workspace, wrongWorkspace, profile } = props.context;
  const authority = JSON.stringify([
    workspace?.id, wrongWorkspace, profile.user_id, profile.is_fde_admin, profile.data_scope, profile.dept_id,
    [...profile.permissions].sort(), [...(profile.role_ids ?? [])].sort(), [...(profile.dept_descendants ?? [])].sort(),
  ]);
  return <WorkspaceTools key={authority} {...props} />;
}

function WorkspaceTools({ context, onChange }: WorkspacePickerProps) {
  const { profile, workspaces, workspace } = context;
  const [managementOpen, setManagementOpen] = useState(false);
  return <div className="workspace-tool-row">
    {profile.is_fde_admin && workspaces.length > 1
      ? <Select virtual={false} aria-label="企业工作空间" className="workspace-picker" value={workspace?.id}
        onChange={onChange} options={workspaces.map((item) => ({ value: item.id, label: item.name }))} />
      : <span className="workspace-title" title={workspace?.name}>{workspace?.name ?? '尚未建立企业工作空间'}</span>}
    {profile.is_fde_admin && <FdeWorkspaceManagement context={context} open={managementOpen} onOpenChange={setManagementOpen} />}
    <QuickSearch context={context} shortcutDisabled={managementOpen} />
  </div>;
}
