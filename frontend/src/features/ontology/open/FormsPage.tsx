import { DrawerForm, ProFormSelect, ProFormText } from '@ant-design/pro-components';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, App, Button, Descriptions, Drawer, Empty, Space } from 'antd';
import { useEffect, useState } from 'react';
import { BusinessTable } from '../../../components/BusinessTable';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useHistoryRecheck } from '../../history/use-history-recheck';
import { useOntologyList } from './resources';
import type { Entry, ObjectView } from './types';

const forms = '/ontology/forms';

export function FormsPage({ api, hasWorkspace, canSubmit }: { api: Api; hasWorkspace: boolean; canSubmit: boolean }) {
  const list = useOntologyList<ObjectView>(api, forms, hasWorkspace);
  const [selected, setSelected] = useState<{ form: ObjectView; edit: boolean }>();
  if (!hasWorkspace) return <Empty description="请先选择工作空间" />;
  return <>
    {list.query.isError && <Alert type="error" message={errorMessage(list.query.error)} />}
    <BusinessTable id="ontologyForms" rowKey="id" rows={list.query.isFetching || list.query.isError ? [] : list.query.data?.rows ?? []} remote={list.remote}
      loading={list.query.isPending} onRefresh={async () => { await list.query.refetch(); }} columns={[
        { title: '补录表单', dataIndex: 'name' }, { title: '版本', dataIndex: 'version' },
        { title: '状态', render: (_, row) => row.active ? '可填写' : '已停用' },
        { title: '操作', render: (_, row) => <Space>
          {canSubmit && row.active && <Button type="link" onClick={() => setSelected({ form: row, edit: true })}>填写</Button>}
          <Button type="link" onClick={() => setSelected({ form: row, edit: false })}>补录历史</Button>
        </Space> },
      ]} />
    {selected?.edit && <FillForm key={selected.form.id} api={api} object={selected.form} close={() => setSelected(undefined)} />}
    {selected && !selected.edit && <FormHistory key={selected.form.id} api={api} object={selected.form} close={() => setSelected(undefined)}
      accessLost={() => { void list.query.refetch(); }} />}
  </>;
}

function FillForm({ api, object, close }: { api: Api; object: ObjectView; close: () => void }) {
  const { message } = App.useApp();
  const cache = useQueryClient();
  const fields = object.form_fields.flatMap((code) => object.fields.filter((field) => field.code === code));
  return <DrawerForm<Record<string, string>> title={`填写${object.name}`} open width={560}
    onOpenChange={(open) => { if (!open) close(); }} drawerProps={{ destroyOnHidden: true }}
    submitter={{ searchConfig: { submitText: '提交补录' } }} onFinish={async (values) => {
      try {
        await api(`${forms}/${object.id}/entries`, { method: 'POST', body: { object_version: object.version, values } });
        await cache.invalidateQueries({ queryKey: ['open-ontology'] });
        void message.success('补录已登记'); close(); return true;
      } catch (error) { void message.error(errorMessage(error)); return false; }
    }}>
    {fields.map((field) => field.kind === 'enum' ? <ProFormSelect key={field.code} name={field.code}
      label={field.name} options={field.options.map((option) => ({ label: option, value: option }))}
      rules={[{ required: field.required }]} /> : <ProFormText key={field.code} name={field.code} label={field.name}
      rules={[{ required: field.required }]} fieldProps={{
        type: field.kind === 'date' ? 'date' : 'text', inputMode: field.kind === 'number' ? 'decimal' : undefined,
      }} />)}
  </DrawerForm>;
}

function FormHistory({ api, object, close, accessLost }: { api: Api; object: ObjectView; close: () => void; accessLost: () => void }) {
  const cache = useQueryClient();
  const [entryId, setEntryId] = useState<number>();
  const [visible, setVisible] = useState(() => document.visibilityState !== 'hidden');
  const [revision, advanceRevision] = useState(0);
  const [denied, setDenied] = useState(false);
  const path = `${forms}/${object.id}/entries`;
  const list = useOntologyList<Entry>(api, path, visible && !denied, {}, revision);
  const detail = useQuery({
    queryKey: ['open-ontology', 'entry', object.id, entryId, revision], enabled: entryId !== undefined && visible && !denied,
    gcTime: 0, queryFn: ({ signal }) => api<Entry>(`${path}/${entryId}`, { signal }),
  });
  useHistoryRecheck(!denied, () => { advanceRevision((value) => value + 1); setVisible(true); }, () => setVisible(false));
  const rejected = [list.query.error, detail.error].some((error) =>
    error instanceof ApiError && [401, 403, 404].includes(error.status));
  useEffect(() => {
    if (!rejected || denied) return;
    setDenied(true);
    setEntryId(undefined);
    cache.removeQueries({ queryKey: ['open-ontology', path] });
    cache.removeQueries({ queryKey: ['open-ontology', 'entry', object.id] });
    accessLost();
  }, [accessLost, cache, denied, object.id, path, rejected]);
  const data = visible && !denied && !rejected && list.query.isSuccess && detail.isSuccess && !detail.isFetching ? detail.data : undefined;
  return <Drawer title={`${object.name} · 补录历史`} open width={720} onClose={close}>
    {denied && <Alert type="error" message="当前数据范围内无法访问该对象的补录历史" />}
    {list.query.isError && <Alert type="error" message={errorMessage(list.query.error)} />}
    <BusinessTable id="ontologyFormHistory" rowKey="id"
      rows={visible && !denied && !rejected && list.query.isSuccess ? list.query.data.rows : []} remote={list.remote}
      loading={list.query.isPending} columns={[
        { title: '提交时间', render: (_, row) => new Date(row.created_at).toLocaleString('zh-CN') },
        { title: '表单版本', dataIndex: 'object_version' },
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => setEntryId(row.id)}>查看详情</Button> },
      ]} />
    {detail.error && <Alert type="error" message={errorMessage(detail.error)} />}
    {data && <Descriptions title="补录记录" column={1} bordered items={Object.entries(data.values)
      .map(([key, value]) => ({ key, label: data.field_labels?.[key] ?? key, children: value ?? '—' }))} />}
  </Drawer>;
}
