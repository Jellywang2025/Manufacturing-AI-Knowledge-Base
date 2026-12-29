import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, App, Button, Descriptions, Drawer, Empty, Select, Space, Tabs, Tag } from 'antd';
import { useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { ChangeDiff } from '../../../components/diff/ChangeDiff';
import { errorMessage, type Api } from '../../../lib/api';
import { historyQuery, readHistoryRestore } from '../../history/api';
import { MappingPage } from '../mapping/MappingPage';
import { ObjectCanvas } from './ObjectCanvas';
import { ObjectEditor } from './ObjectEditor';
import { useOntologyList } from './resources';
import { capabilityLabels, type GraphObject, type ObjectGraph, type ObjectVersion, type ObjectView } from './types';

const path = '/ontology/objects';

export function OpenOntologyPage({ api, hasWorkspace, canEdit, canReadObjects, canActivateMapping }: {
  api: Api; hasWorkspace: boolean; canEdit: boolean; canReadObjects: boolean; canActivateMapping: boolean;
}) {
  const [search, setSearch] = useSearchParams();
  const recovery = readHistoryRestore(search).requested;
  const [active, setActive] = useState(recovery ? 'mapping' : 'objects');
  useEffect(() => { if (recovery) setActive('mapping'); }, [recovery]);
  if (!hasWorkspace) return <Empty description="请先选择工作空间" />;
  if (!canReadObjects) return <MappingPage api={api} hasWorkspace canEdit={canActivateMapping} />;
  return <Tabs activeKey={recovery ? 'mapping' : active} onChange={(tab) => {
    setActive(tab);
    if (tab === 'objects' && recovery) {
      const next = new URLSearchParams(search);
      next.delete(historyQuery('restore'));
      next.delete(historyQuery('restorePeer'));
      setSearch(next, { replace: true });
    }
  }} items={[
    { key: 'objects', label: '开放本体', children: <Objects api={api} canEdit={canEdit} /> },
    { key: 'mapping', label: '落仓映射', children: <MappingPage api={api} hasWorkspace canEdit={canActivateMapping} /> },
  ]} />;
}

function Objects({ api, canEdit }: { api: Api; canEdit: boolean }) {
  const { message, modal } = App.useApp();
  const cache = useQueryClient();
  const [state, setState] = useState('');
  const [editing, setEditing] = useState<ObjectView | 'new'>();
  const [selected, setSelected] = useState<GraphObject>();
  const graph = useQuery({ queryKey: ['open-ontology', 'graph'],
    queryFn: ({ signal }) => api<ObjectGraph>(`${path}/graph`, { signal }),
  });
  const list = useOntologyList<ObjectView>(api, path, true, state ? { status: state } : {});
  const objects = graph.data?.objects ?? [];
  const save = useMutation({ mutationFn: (request: { url: string; method: string; body: object }) =>
    api(request.url, { method: request.method, body: request.body }),
  });
  const loadEditor = useMutation({ mutationFn: (id: number) => api<ObjectView>(`${path}/${id}`),
    onSuccess: setEditing, onError: (error) => { void message.error(errorMessage(error)); },
  });
  async function apply(request: { url: string; method: string; body: object }) {
    try {
      await save.mutateAsync(request);
      await cache.invalidateQueries({ queryKey: ['open-ontology'] });
      setEditing(undefined);
      void message.success('业务对象已保存');
      return true;
    } catch (error) { void message.error(errorMessage(error)); return false; }
  }
  return <>
    {graph.isError && <Alert type="error" message={errorMessage(graph.error)} />}
    {graph.data && <ObjectCanvas objects={objects} onSelect={(code) => setSelected(objects.find((row) => row.code === code))} />}
    {list.query.isError && <Alert type="error" message={errorMessage(list.query.error)} />}
    <BusinessTable id="ontologyObjects" rows={list.query.data?.rows ?? []} rowKey="id" remote={list.remote}
      loading={list.query.isPending} onRefresh={async () => { await Promise.all([list.query.refetch(), graph.refetch()]); }}
      toolbar={[
        <Select key="status" aria-label="对象状态" value={state} onChange={(value) => { setState(value); list.resetPage(); }}
          options={[{ value: '', label: '全部状态' }, { value: 'active', label: '启用' }, { value: 'inactive', label: '停用' }]} />,
        canEdit && <Button key="add" type="primary" onClick={() => setEditing('new')}>新建业务对象</Button>,
      ]} columns={[
        { title: '对象', dataIndex: 'name', render: (_, row) => <Button type="link" onClick={() => setSelected(row)}>{row.name}</Button> },
        { title: '业务能力', render: (_, row) => row.capabilities.map((capability) => <Tag key={capability}>{capabilityLabels[capability]}</Tag>) },
        { title: '状态', render: (_, row) => row.active ? '启用' : '停用' },
        { title: '版本', dataIndex: 'version' },
        { title: '操作', render: (_, row) => canEdit && <Space>
          <Button type="link" disabled={loadEditor.isPending} onClick={() => loadEditor.mutate(row.id)}>编辑</Button>
          {row.active && <Button type="link" danger onClick={() => modal.confirm({
            title: `停用${row.name}`, content: '此对象的表单将停止接收补录。',
            onOk: async () => { await apply({ url: `${path}/${row.id}`, method: 'DELETE', body: { version: row.version } }); },
          })}>停用</Button>}
        </Space> },
      ]} />
    {editing && <ObjectEditor api={api} draft={editing === 'new' ? undefined : editing} objects={objects}
      onClose={() => setEditing(undefined)} onSave={({ code, ...definition }) => editing === 'new'
        ? apply({ url: path, method: 'POST', body: { code, ...definition } })
        : apply({ url: `${path}/${editing.id}`, method: 'PUT', body: { ...definition, version: editing.version } })} />}
    {selected && <ObjectDetails key={selected.code} api={api} selected={selected} onClose={() => setSelected(undefined)} />}
  </>;
}

function ObjectDetails({ api, selected, onClose }: { api: Api; selected: GraphObject; onClose: () => void }) {
  const history = useOntologyList<ObjectVersion>(api, `${path}/${selected.built_in ? 0 : selected.id}/versions`, !selected.built_in);
  const [comparison, setComparison] = useState<number[]>([]);
  const rows = history.query.data?.rows ?? [];
  const [after, before] = rows.filter((row) => comparison.includes(row.id)).sort((a, b) => b.version - a.version);
  return <Drawer title={selected.name} open width={720} onClose={onClose}>
    <Descriptions size="small" column={1} items={[
      { key: 'fields', label: '属性', children: selected.fields.map((field) => field.name).join('、') },
      { key: 'relations', label: '关系', children: selected.relations.map((relation) => relation.name).join('、') || '—' },
      { key: 'abilities', label: '能力', children: selected.capabilities.map((item) => capabilityLabels[item]).join('、') },
    ]} />
    {!selected.built_in && <>
      <h3>版本历史</h3>
      <BusinessTable id="objectVersions" remote={history.remote} rows={rows} loading={history.query.isPending} rowKey="id"
        selection={{ selectedRowKeys: comparison, onChange: (keys) => setComparison(keys.slice(-2).map(Number)) }} columns={[
          { title: '版本', dataIndex: 'version' }, { title: '名称', render: (_, row) => row.definition.name },
          { title: '修改时间', render: (_, row) => new Date(row.created_at).toLocaleString('zh-CN') },
        ]} />
      {after && before && <ChangeDiff before={JSON.stringify(before.definition, null, 2)} after={JSON.stringify(after.definition, null, 2)}
        beforeTitle={`版本 ${before.version}`} afterTitle={`版本 ${after.version}`} />}
    </>}
  </Drawer>;
}
