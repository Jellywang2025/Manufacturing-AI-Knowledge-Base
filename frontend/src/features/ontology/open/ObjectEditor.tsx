import { DrawerForm, ProFormList, ProFormSelect, ProFormSwitch, ProFormText } from '@ant-design/pro-components';
import { useQuery } from '@tanstack/react-query';
import { Col, Form, Row } from 'antd';
import type { Api } from '../../../lib/api';
import { capabilityLabels, type GraphObject, type ObjectDefinition, type ObjectView } from './types';

type Editor = ObjectDefinition & { code: string };
type Organization = { id: number; name?: string; username?: string; is_active: boolean };
const kinds = { text: '文本', number: '数值', date: '日期', enum: '枚举' };
const codeRule = { required: true, pattern: /^[a-z][a-z0-9_]{0,63}$/, message: '请输入英文字母开头的小写编号' };

export function ObjectEditor({ api, draft, objects, onClose, onSave }: {
  api: Api; draft?: ObjectView; objects: GraphObject[]; onClose: () => void; onSave: (values: Editor) => Promise<boolean>;
}) {
  const [form] = Form.useForm<Editor>();
  const fields = Form.useWatch('fields', form) as Editor['fields'] | undefined;
  const departments = useQuery({ queryKey: ['open-ontology', 'organization', 'departments'],
    queryFn: ({ signal }) => api<Organization[]>('/system/depts', { signal }),
  });
  const users = useQuery({ queryKey: ['open-ontology', 'organization', 'users'],
    queryFn: ({ signal }) => api<Organization[]>('/system/users', { signal }),
  });
  return <DrawerForm<Editor> title={draft ? '编辑业务对象' : '新建业务对象'} width={720} open form={form}
    onOpenChange={(open) => { if (!open) onClose(); }} drawerProps={{ destroyOnHidden: true }}
    initialValues={draft ?? { active: true, fields: [], capabilities: [], relations: [], form_fields: [] }}
    onFinish={onSave}>
    <Row gutter={12}>
      <Col span={12}><ProFormText name="code" label="对象编号" disabled={Boolean(draft)} rules={[codeRule]} /></Col>
      <Col span={12}><ProFormText name="name" label="对象名称" rules={[{ required: true, max: 120 }]} /></Col>
      <Col span={12}><ProFormSelect name="department_id" label="数据归属部门" options={(departments.data ?? [])
        .filter((row) => row.is_active).map((row) => ({ value: row.id, label: row.name }))} /></Col>
      <Col span={12}><ProFormSelect name="owner_user_id" label="数据负责人" options={(users.data ?? [])
        .filter((row) => row.is_active).map((row) => ({ value: row.id, label: row.username }))} /></Col>
    </Row>
    <ProFormSwitch name="active" label="启用对象" />
    <ProFormSelect name="capabilities" label="业务能力" mode="multiple"
      options={Object.entries(capabilityLabels).map(([value, label]) => ({ value, label }))} />
    <ProFormList name="fields" label="属性" creatorButtonProps={{ creatorButtonText: '添加属性' }}
      creatorRecord={{ kind: 'text', required: false, options: [] }}>
      <Row gutter={8}>
        <Col span={6}><ProFormText name="code" label="属性编号" rules={[codeRule]} /></Col>
        <Col span={6}><ProFormText name="name" label="显示名称" rules={[{ required: true }]} /></Col>
        <Col span={6}><ProFormSelect name="kind" label="类型" valueEnum={kinds} rules={[{ required: true }]} /></Col>
        <Col span={4}><ProFormSwitch name="required" label="必填" /></Col>
      </Row>
      <ProFormSelect name="options" label="枚举选项（枚举类型时填写）" mode="tags" />
    </ProFormList>
    <ProFormSelect name="form_fields" label="补录表单字段" mode="multiple" options={(fields ?? draft?.fields ?? [])
      .filter((field) => field?.code).map((field) => ({ value: field.code, label: field.name || field.code }))} />
    <ProFormList name="relations" label="业务关系" creatorButtonProps={{ creatorButtonText: '添加关系' }}>
      <Row gutter={8}>
        <Col span={7}><ProFormText name="code" label="关系编号" rules={[codeRule]} /></Col>
        <Col span={7}><ProFormText name="name" label="关系名称" rules={[{ required: true }]} /></Col>
        <Col span={9}><ProFormSelect name="target" label="关联对象" rules={[{ required: true }]}
          options={objects.map((object) => ({ value: object.code, label: object.name }))} /></Col>
      </Row>
    </ProFormList>
  </DrawerForm>;
}
