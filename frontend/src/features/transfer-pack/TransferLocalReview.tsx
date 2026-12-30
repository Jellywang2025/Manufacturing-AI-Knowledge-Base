import { Alert, Button, Card, InputNumber, Space, Spin, Tag } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { root, sections } from './api';

const paths = { ontology: '/data/mapping', metrics: '/data/metrics',
  guides: '/knowledge/rule-assets', milestones: '/fde/checklists' };
type Review = { code: string; section: keyof typeof paths; status: 'pending' | 'bound'; bound_id: number | null };
type Page = { items: Review[]; total: number };

export function TransferLocalReview({ api, workspaceId, revision, refresh }: {
  api: Api; workspaceId: number; revision: number; refresh: () => void;
}) {
  const [page, setPage] = useState(1);
  const [selected, choose] = useState<Review>();
  const [target, setTarget] = useState<number | null>(null);
  const result = useResource<Page>(api, root + '/local-review?limit=20&offset=' + (page - 1) * 20, revision);
  const mutation = useMutation();
  const rows = result.value?.items ?? [];
  if (!rows.length && !result.error && page === 1) return null;
  return <Card size="small" title="待补本地配置">
    {result.error && <Alert type="error" showIcon message={result.error} />}
    <BusinessTable<Review> id="transfer-local-review" rows={rows} rowKey={(row) => row.section + ':' + row.code}
      loading={result.pending} compact onRefresh={refresh} remote={{
        total: result.value?.total ?? 0, page, size: 20, fixedSize: true, onPage: setPage,
      }} columns={[
        { title: '配置段', render: (_, row) => sections[row.section] },
        { title: '便携编号', dataIndex: 'code' },
        { title: '状态', render: (_, row) => row.status === 'bound' ? <Tag color="green">已关联本地配置</Tag> : <Tag>待本地补齐</Tag> },
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => {
          setTarget(row.bound_id); choose(row);
        }}>核对本地配置</Button> },
      ]} />
    {selected && <WorkbenchDrawer title={'本地复核 · ' + sections[selected.section]}
      onDismiss={mutation.pending ? undefined : () => choose(undefined)}>
      <Space direction="vertical">
        <Alert showIcon type="info" message="请在目标厂补齐业务内容并走原有核验流程，再关联已就绪的配置。" />
        <a href={paths[selected.section] + '?workspace=' + workspaceId}>打开目标厂配置</a>
        <label>目标配置记录编号{' '}<InputNumber value={target} min={1} precision={0} onChange={setTarget} /></label>
        <Button type="primary" loading={mutation.pending} disabled={!target} onClick={() => {
          if (!target) return;
          void mutation.run(async () => {
            await api(root + '/local-review/' + selected.section + '/' + encodeURIComponent(selected.code) + '/binding',
              { method: 'PUT', body: { target_id: target } });
            choose(undefined);
            refresh();
          }, '已关联本地配置');
        }}>关联已就绪配置</Button>
        {mutation.pending && <Spin />}
        {mutation.result.error && <Alert type="error" showIcon message={mutation.result.error} />}
      </Space>
    </WorkbenchDrawer>}
  </Card>;
}
