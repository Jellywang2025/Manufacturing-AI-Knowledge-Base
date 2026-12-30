import ReactDiffViewer from 'react-diff-viewer-continued';
import { Alert, Button, Space, Spin } from 'antd';
import { AssetLedger } from '../rule-assets/AssetLedger';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { marginPath, type Change } from './api';

const labels: Record<string, string> = {
  costs: '补录依据', policy: '裁决口径', decided: '处置低毛利提案',
  revenue_source: '签认收入来源', snapshot: '封存月度依据',
};

export function MarginHistory({ api, workspaceId, revision, refresh, selected, open }: {
  api: Api; workspaceId: number; revision: number; refresh: () => void; selected?: number;
  open: (id?: number) => void;
}) {
  const detail = useResource<Change>(api, selected ? marginPath + '/history/' + selected : null, revision);
  return <>
    <AssetLedger<Change> api={api} name="margin-history" workspaceId={workspaceId}
      path={marginPath + '/history'} revision={revision} refresh={refresh}
      statuses={Object.keys(labels)} columns={[
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => open(row.id)}>{labels[row.status] ?? row.status}</Button> },
        { title: '原单', render: (_, row) => row.order_no ?? '企业口径' },
        { title: '操作人编号', render: (_, row) => row.actor_id ?? '系统' },
        { title: '时间', render: (_, row) => new Date(row.created_at).toLocaleString('zh-CN') },
      ]} />
    {selected && <WorkbenchDrawer title="毛利历史详情" size="compare" onDismiss={() => open()}>
      {detail.error ? <Alert type="error" showIcon message={detail.error} />
        : detail.value ? <Space direction="vertical" style={{ width: '100%' }}>
          <strong>{labels[detail.value.status] ?? detail.value.status}</strong>
          <ReactDiffViewer oldValue={JSON.stringify(detail.value.before ?? {}, null, 2)}
            newValue={JSON.stringify(detail.value.after, null, 2)} splitView leftTitle="变更前" rightTitle="变更后" />
        </Space> : <Spin />}
    </WorkbenchDrawer>}
  </>;
}
