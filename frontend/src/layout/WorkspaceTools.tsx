import { Select } from 'antd';
import type { PageContext } from '../routes/page';

export function WorkspacePicker({ context, onChange }: { context: PageContext; onChange: (id: number) => void }) {
  const { profile, workspaces, workspace } = context;
  if (profile.is_fde_admin && workspaces.length > 1) {
    return <Select virtual={false} aria-label="企业工作空间" className="workspace-picker" value={workspace?.id}
      onChange={onChange} options={workspaces.map((item) => ({ value: item.id, label: item.name }))} />;
  }
  return <span className="workspace-title" title={workspace?.name}>{workspace?.name ?? '尚未建立企业工作空间'}</span>;
}
