import { ProFormSelect, ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, List, Spin, Tag } from 'antd';
import { useState } from 'react';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { MarginWriteForm } from './MarginEditor';
import { basisNames, marginPath, type Basis } from './api';

type Source = { basis: Basis; table_name: string; fields: string[]; revision: number;
  amount_field?: string; red_reference_field?: string; reference?: string };
type Registry = { mapping_id: number | null; items: Source[] };
type Form = { amount_field: string; red_reference_field?: string; reference: string };

export function MarginSources({ api, close }: { api: Api; close: () => void }) {
  const [revision, setRevision] = useState(0);
  const [active, setActive] = useState<Source>();
  const [error, setError] = useState<string>();
  const results = useResource<Registry>(api, marginPath + '/revenue-sources', revision);
  const mappingId = results.value?.mapping_id;
  if (active && mappingId) return <MarginWriteForm<Form> title={'签认不含税来源 · ' + basisNames[active.basis]}
    initialValues={active} close={() => { setActive(undefined); setError(undefined); }}
    submit={async (values) => {
      try {
        await api(marginPath + '/revenue-sources', { method: 'PUT', body: {
          ...values, mapping_id: mappingId, basis: active.basis, table_name: active.table_name,
          revision: active.revision,
        } });
        setRevision((value) => value + 1);
        return true;
      } catch (failure) {
        setError(errorMessage(failure));
        return false;
      }
    }}>
    {error && <Alert type="error" message={error} showIcon />}
    <ProFormSelect name="amount_field" label="已核对的不含税金额字段" rules={[{ required: true }]}
      options={active.fields.map((value) => ({ value, label: value }))} />
    {active.basis === 'invoice' && <ProFormSelect name="red_reference_field" label="红字对应的原票号字段"
      options={active.fields.map((value) => ({ value, label: value }))} />}
    <ProFormTextArea name="reference" label="财务核对依据" rules={[{ required: true, whitespace: true }]}
      fieldProps={{ maxLength: 1000 }} />
  </MarginWriteForm>;
  return <WorkbenchDrawer title="签认不含税收入来源" onDismiss={close}>
    {results.error ? <Alert type="error" message={results.error} showIcon />
      : results.value ? <List dataSource={results.value.items}
        locale={{ emptyText: '请先完成数据落仓和本体映射。' }}
        renderItem={(row) => <List.Item actions={[<Button key="edit" onClick={() => setActive(row)}>签认</Button>]}>
          <List.Item.Meta title={basisNames[row.basis] + ' · ' + row.table_name} />
          <Tag>{row.revision ? '已签认' : '待签认'}</Tag>
        </List.Item>} /> : <Spin />}
  </WorkbenchDrawer>;
}
