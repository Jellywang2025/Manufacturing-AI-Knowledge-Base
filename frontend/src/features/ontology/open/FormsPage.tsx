import { DrawerForm, ProFormSelect, ProFormText } from '@ant-design/pro-components';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, App, Button, Descriptions, Drawer, Empty, Space } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../../components/BusinessTable';
import { errorMessage, type Api } from '../../../lib/api';
import { useOntologyList } from './resources';
import type { Entry, ObjectView } from './types';

const forms = '/ontology/forms';

export function FormsPage({ api, hasWorkspace, canSubmit }: { api: Api; hasWorkspace: boolean; canSubmit: boolean }) {
  const list = useOntologyList<ObjectView>(api, forms, hasWorkspace);
  const [selected, setSelected] = useState<{ form: ObjectView; edit: boolean }>();
  if (!hasWorkspace) return <Empty description="请先选择工作空间" />;
  return <>
    {list.query.isError && <Alert type="error" message={errorMessage(list.query.error)} />}
    <BusinessTable id="ontologyForms" rowKey="id" rows={list.query.data?.rows ?? []} remote={list.remote}
      loading={list.query.isPending} onRefresh={async () => { await list.query.refetch(); }} columns={[
        { title: '补录表单', dataIndex: 'name' }, { title: '版本', dataIndex: 'version' },
        { title: '状态', render: (_, row) => row.active ? '可填写' : '已停用' },
        { title: '操作', render: (_, row) => <Space>
          {canSubmit && row.active && <Button type="link" onClick={() => setSelected({ form: row, edit: true })}>填写</Button>}
          <Button type="link" onClick={() => setSelected({ form: row, edit: false })}>补录历史</Button>
        </Space> },
      ]} />
    {selected?.edit && <FillForm key={selected.form.id} api={api} object={selected.form} close={() => setSelected(undefined)} />}
    {selected && !selected.edit && <FormHistory key={selected.form.id} api={api} object={selected.form} close={() => setSelected(undefined)} />}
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

function FormHistory({ api, object, close }: { api: Api; object: ObjectView; close: () => void }) {
  const list = useOntologyList<Entry>(api, `${forms}/${object.id}/entries`, true);
  const [entryId, setEntryId] = useState<number>();
  const detail = useQuery({ queryKey: ['open-ontology', 'entry', object.id, entryId], enabled: entryId !== undefined,
    queryFn: ({ signal }) => api<Entry>(`${forms}/${object.id}/entries/${entryId}`, { signal }),
  });
  return <Drawer title={`${object.name} · 补录历史`} open width={720} onClose={close}>
    {list.query.isError && <Alert type="error" message={errorMessage(list.query.error)} />}
    <BusinessTable id="ontologyFormHistory" rowKey="id" rows={list.query.data?.rows ?? []} remote={list.remote}
      loading={list.query.isPending} columns={[
        { title: '提交时间', render: (_, row) => new Date(row.created_at).toLocaleString('zh-CN') },
        { title: '表单版本', dataIndex: 'object_version' },
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => setEntryId(row.id)}>查看详情</Button> },
      ]} />
    {detail.error && <Alert type="error" message={errorMessage(detail.error)} />}
    {detail.data && <Descriptions title="补录记录" column={1} bordered items={Object.entries(detail.data.values)
      .map(([key, value]) => ({ key, label: detail.data?.field_labels?.[key] ?? key, children: value ?? '—' }))} />}
  </Drawer>;
}
