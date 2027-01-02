import { Alert, Button, Card, Select, Space, Tag } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { root } from './api';

type Template = { code: string; kind: string; fields: Record<string, string>;
  status: 'configured' | 'pending_binding'; bound_code: string | null };
type Connector = { code: string; kind: string; verified: boolean };

export function TransferConnectors({ api, workspaceId, revision, refresh }: {
  api: Api; workspaceId: number; revision: number; refresh: () => void;
}) {
  const [selected, setSelected] = useState<Template>();
  const [target, setTarget] = useState<string>();
  const definitions = useResource<Template[]>(api, root + '/connector-templates', revision, false, true);
  const configured = useResource<{ items: Connector[] }>(api, selected ? '/external-actions/connectors?limit=100' : null, revision);
  const mutation = useMutation();
  const source = '/business/external-actions?workspace=' + workspaceId;
  const rows = Array.isArray(definitions.value) ? definitions.value : [];
  if (!rows.length && !definitions.error) return null;
  return <Card size="small" title="迁厂连接器字段模板">
    {definitions.error && <Alert type="error" showIcon message={definitions.error} />}
    <BusinessTable<Template> id="transfer-connectors" rows={rows} rowKey="code" compact columns={[
      { title: '模板编号', dataIndex: 'code' },
      { title: '类型', dataIndex: 'kind' },
      { title: '目标配置', render: (_, row) => row.bound_code ?? <Tag>待绑定</Tag> },
      { title: '操作', render: (_, row) => <Button type="link" onClick={() => {
        setTarget(row.bound_code ?? undefined); setSelected(row);
      }}>核对并绑定</Button> },
    ]} />
    {selected && <WorkbenchDrawer title={'连接器字段 · ' + selected.code}
      onDismiss={mutation.pending ? undefined : () => setSelected(undefined)}>
      <Space direction="vertical" style={{ width: '100%' }}>
        <ul>{Object.entries(selected.fields).map(([name, kind]) => <li key={name}>{name} · {kind}</li>)}</ul>
        <a href={source}>打开目标厂连接器配置与核验</a>
        {configured.error && <Alert type="error" showIcon message={configured.error} />}
        <Select aria-label="选择目标厂连接器" placeholder="选择目标厂同类型配置" style={{ width: '100%' }}
          value={target} onChange={setTarget} options={(configured.value?.items ?? [])
            .filter((item) => item.kind === selected.kind).map((item) => ({
              value: item.code, label: item.code + (item.verified ? ' · 已核验' : ' · 待核验'),
            }))} />
        <Button type="primary" loading={mutation.pending} disabled={!target} onClick={() => {
          if (!target) return;
          void mutation.run(async () => {
            await api(root + '/connector-templates/' + encodeURIComponent(selected.code) + '/binding', {
              method: 'PUT', body: { target_code: target },
            });
            setSelected(undefined);
            refresh();
          }, '本地连接器字段已绑定');
        }}>绑定本地配置</Button>
        {mutation.result.error && <Alert type="error" showIcon message={mutation.result.error} />}
      </Space>
    </WorkbenchDrawer>}
  </Card>;
}
