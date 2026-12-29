import { DrawerForm, ProTable, type ProColumns } from '@ant-design/pro-components';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, App, Button, Card, Collapse, DatePicker, Descriptions, Drawer, Form, Input, Select, Space, Tabs, Tag, Typography } from 'antd';
import { useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { errorMessage } from '../../lib/api';
import type { PageContext } from '../../routes/page';
import { dataScopes, type DataScope, type Employee, type Role } from '../system/types';
import { platformName, platformNames, platforms, type Platform } from './entry';

type Config = {
  id: number; provider: Platform; tenant_id: string; app_id: string; redirect_uri: string;
  enabled: boolean; card_template_id?: string; synced_at?: string;
};
type ConfigForm = Pick<Config, 'tenant_id' | 'app_id' | 'redirect_uri' | 'card_template_id'> & {
  app_secret: string; callback_token: string; encoding_key?: string;
};
type Member = {
  id: number; external_id: string; name: string; department_ids: string[];
  available: boolean; status: 'pending' | 'active' | 'disabled'; updated_at: string;
  user_id?: number; role_ids: number[];
};
type Department = { id: string; name: string; parent_id?: string };
type List<T> = { items: T[]; total: number; limit: number; offset: number };
type History = {
  id: number; kind: string; status: string; title: string; created_at: string; actor_id: number | null;
  delivery_status?: string | null;
  detail: Record<string, unknown>;
};
type BindForm = { user_id: number; role_ids: number[] };
type HistoryAction = { report_id: number; status: string } | { refresh_status: string } | { delivery_status: string };

const labels: Record<string, string> = {
  provider: '平台配置', sync: '组织同步', binding: '员工绑定', delivery: '原卡投递', receipt: '原卡回执',
  replay: '回放与影子', sandbox: '华兴联调', awaiting_config: '待配置', enabled: '已启用', disabled: '已停用',
  pending: '待激活', active: '已激活', succeeded: '已完成', running: '同步中', superseded: '已被新批次取代',
  failed: '失败', cancelled: '已取消', sent: '已送达', refreshing: '刷新中', refreshed: '已刷新', uncertain: '待核实', expired: '凭证已过期',
  review_required: '待人工核实', awaiting_code: '等待原卡取码', skipped: '已跳过旧版', read_latest: '请查看最新提案', passed: '已通过', unavailable: '不可刷新',
};
const showStatus = (value: string) => <Tag color={['succeeded', 'active', 'refreshed', 'passed'].includes(value)
  ? 'success' : ['failed', 'uncertain', 'review_required', 'awaiting_code'].includes(value) ? 'warning' : 'default'}>{labels[value] ?? value}</Tag>;
const displayTime = (value?: string) => value ? new Date(value).toLocaleString('zh-CN') : '—';

export function ImPage({ context }: { context: PageContext }) {
  if (!context.profile.is_fde_admin) return <Alert showIcon type="warning" message="只有授权管理员可以管理办公平台组织" />;
  if (!context.workspace || context.wrongWorkspace) return <Alert showIcon type="warning" message="请选择企业工作空间" />;
  return <WorkspaceIm key={context.workspace.id} context={context} workspace={context.workspace.id} />;
}

function WorkspaceIm({ context, workspace }: { context: PageContext; workspace: number }) {
  const [search, setSearch] = useSearchParams();
  const rawPlatform = search.get('provider') ?? '';
  const platform: Platform = platformName(rawPlatform) ? rawPlatform : 'feishu';
  const active = search.get('tab') ?? 'organization';
  const query = useQuery({ queryKey: ['im', workspace, 'config'], queryFn: ({ signal }) => context.api<Config[]>('/im/providers', { signal }) });
  const config = query.data?.find((entry) => entry.provider === platform);
  const { message, modal } = App.useApp();
  const cache = useQueryClient();
  const invalidate = () => cache.invalidateQueries({ queryKey: ['im', workspace] });
  const mutate = useMutation({
    mutationFn: (action: 'sync' | 'disable') => context.api(`/im/providers/${platform}/${action}`, { method: 'POST' }),
    onSuccess: (_data, action) => { void message.success(action === 'sync' ? '通讯录同步完成' : '平台已停用'); },
    onError: (failure) => { void message.error(errorMessage(failure)); },
    onSettled: invalidate,
  });
  const setTab = (key: string) => setSearch((previous) => {
    const next = new URLSearchParams(previous);
    next.set('tab', key);
    return next;
  }, { replace: true });

  return <div className="page-stack">
    <div className="page-heading"><h1>组织账号与办公平台登录</h1><Link to={`/history?workspace=${workspace}&history.category=business`}>全站历史</Link></div>
    {query.error && <Alert showIcon type="error" message={errorMessage(query.error)} />}
    <Tabs activeKey={active} onChange={setTab} destroyOnHidden items={[
      { key: 'organization', label: '组织与绑定', children: <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Card size="small" loading={query.isPending}>
          <Space wrap>
            <Select aria-label="选择办公平台" value={platform} style={{ minWidth: 128 }}
              options={platformNames.map((value) => ({ value, label: platforms[value] }))}
              onChange={(value) => setSearch((previous) => {
                const next = new URLSearchParams(previous);
                next.set('provider', value);
                next.delete('department');
                next.delete('page');
                return next;
              }, { replace: true })} />
            {config ? showStatus(config.enabled ? 'enabled' : 'disabled') : <Tag>待配置</Tag>}
            <ProviderDrawer key={platform} context={context} platform={platform} config={config} refresh={invalidate} />
            {config?.enabled && <><Button loading={mutate.isPending} type="primary" onClick={() => mutate.mutate('sync')}>同步通讯录</Button>
              <Button danger disabled={mutate.isPending} onClick={() => modal.confirm({ title: '停用此办公平台？',
                content: '此平台已激活的绑定将失效，重新启用后需重新授权。', onOk: () => mutate.mutateAsync('disable') })}>停用</Button>
              <Typography.Text copyable={{ text: `${window.location.origin}/?workspace=${workspace}&provider=${platform}` }}>复制登录入口</Typography.Text></>}
          </Space>
          {config?.synced_at && <div>上次同步 {displayTime(config.synced_at)}</div>}
        </Card>
        {config?.enabled && <MemberTable key={platform} context={context} workspace={workspace} platform={platform} />}
      </Space> },
      { key: 'history', label: '同步与回执历史', children: <ImHistory context={context} workspace={workspace} /> },
      { key: 'cards', label: '互动卡片预览', children: <CardPreviews /> },
    ]} />
  </div>;
}

function ProviderDrawer({ context, platform, config, refresh }: {
  context: PageContext; platform: Platform; config?: Config; refresh: () => Promise<void>;
}) {
  const [form] = Form.useForm<ConfigForm>();
  const { message, modal } = App.useApp();
  const [open, setOpen] = useState(false);
  const callback = `${window.location.origin}/im/oauth/${platform}/callback`;
  return <DrawerForm form={form} title={`${platforms[platform]}应用配置`} width={520} open={open}
    trigger={<Button>{config ? '编辑配置' : '配置应用'}</Button>} scrollToFirstError
    drawerProps={{ destroyOnHidden: true }} onOpenChange={(next) => {
      if (!next && form.isFieldsTouched()) modal.confirm({ title: '放弃未保存的改动？', onOk: () => {
        form.resetFields(); setOpen(false);
      } });
      else setOpen(next);
    }} initialValues={{ ...config, redirect_uri: config?.redirect_uri ?? callback }}
    onFinish={async (values) => {
      try {
        const saved = await context.api<Config>(`/im/providers/${platform}`, { method: 'PUT', body: values });
        await refresh();
        void message.success(`配置已保存。回调编号 ${saved.id}`);
        form.resetFields();
        setOpen(false);
        return true;
      } catch (failure) { void message.error(errorMessage(failure)); return false; }
    }}>
    <Form.Item label="企业标识" name="tenant_id" rules={[{ required: true }]}><Input maxLength={120} /></Form.Item>
    <Form.Item label="应用标识" name="app_id" rules={[{ required: true }]}><Input maxLength={120} /></Form.Item>
    <Form.Item label="应用密钥" name="app_secret" rules={[{ required: true }]}><Input.Password autoComplete="new-password" /></Form.Item>
    <Form.Item label="回调验证密钥" name="callback_token" rules={[{ required: true }]}><Input.Password autoComplete="new-password" /></Form.Item>
    {platform !== 'dingtalk' && <Form.Item label="回调加密密钥" name="encoding_key" rules={[{ required: true }]}><Input.Password autoComplete="new-password" /></Form.Item>}
    {platform === 'dingtalk' && <Form.Item label="已发布卡片模板编号" name="card_template_id"><Input maxLength={120} /></Form.Item>}
    <Form.Item label="授权回跳地址" name="redirect_uri" rules={[{ required: true }]}><Input /></Form.Item>
    {config && <Typography.Paragraph copyable={{ text: `${window.location.origin}/api/v1/im/callbacks/${platform}/${config.id}` }}>
      平台回调地址{platform === 'dingtalk' ? `（路由键 makb-${config.id}）` : ''}
    </Typography.Paragraph>}
  </DrawerForm>;
}

function MemberTable({ context, workspace, platform }: { context: PageContext; workspace: number; platform: Platform }) {
  const [search, write] = useSearchParams();
  const page = Math.max(1, Number(search.get('page')) || 1);
  const limit = Number(search.get('size')) || 20;
  const status = search.get('status') ?? undefined;
  const department = search.get('department') ?? undefined;
  const q = search.get('q') ?? '';
  const [selected, setSelected] = useState<Member>();
  const { message, modal } = App.useApp();
  const cache = useQueryClient();
  const reload = () => cache.invalidateQueries({ queryKey: ['im', workspace] });
  const departments = useQuery({
    queryKey: ['im', workspace, 'departments', platform],
    queryFn: async ({ signal }) => {
      const output: Department[] = [];
      for (let offset = 0; ; offset += 200) {
        const result = await context.api<List<Department>>(`/im/departments?provider=${platform}&limit=200&offset=${offset}`, { signal });
        output.push(...result.items);
        if (output.length >= result.total || !result.items.length) return output;
      }
    },
  });
  const parameters = new URLSearchParams({ provider: platform, limit: String(limit), offset: String((page - 1) * limit) });
  if (status) parameters.set('status', status);
  if (department) parameters.set('department', department);
  if (q) parameters.set('q', q);
  const employees = useQuery({ queryKey: ['im', workspace, 'employees', parameters.toString()],
    queryFn: ({ signal }) => context.api<List<Member>>(`/im/employees?${parameters}`, { signal }) });
  const departmentNames = new Map(departments.data?.map((entry) => [entry.id, entry]));
  function deptLabel(entry: Department) {
    const names = [entry.name];
    const seen = new Set([entry.id]);
    let parent = entry.parent_id;
    while (parent && !seen.has(parent)) {
      const found = departmentNames.get(parent);
      if (!found) break;
      names.unshift(found.name);
      seen.add(parent);
      parent = found.parent_id;
    }
    return names.join(' / ');
  }
  const columns: ProColumns<Member>[] = [
    { title: '员工', dataIndex: 'name', ellipsis: true },
    { title: '部门', render: (_value, row) => row.department_ids.map((id) => departmentNames.get(id)?.name ?? id).join('、') || '—', ellipsis: true },
    { title: '外部标识', dataIndex: 'external_id', copyable: true, ellipsis: true, responsive: ['md'] },
    { title: '状态', dataIndex: 'status', render: (_value, row) => showStatus(row.status) },
    { title: '操作', valueType: 'option', fixed: 'right', render: (_value, row) => [
      <Button key="bind" type="link" disabled={!row.available} onClick={() => setSelected(row)}>{row.status === 'active' ? '编辑' : '激活'}</Button>,
      row.status === 'active' && <Button key="disable" type="link" danger onClick={() => modal.confirm({ title: `停用 ${row.name} 的绑定？`,
        onOk: async () => {
          try {
            await context.api(`/im/employees/${row.id}/disable`, { method: 'POST' });
            await reload(); void message.success('绑定已停用');
          } catch (failure) { void message.error(errorMessage(failure)); throw failure; }
        } })}>停用</Button>,
    ] },
  ];
  const set = (values: Record<string, string | undefined>) => write((previous) => {
    const next = new URLSearchParams(previous);
    next.delete('page');
    for (const [key, value] of Object.entries(values)) if (value) next.set(key, value); else next.delete(key);
    return next;
  }, { replace: true });
  return <>
    {(employees.error || departments.error) && <Alert showIcon type="error" message={errorMessage(employees.error ?? departments.error)} />}
    <ProTable<Member> rowKey="id" columns={columns} search={false} loading={employees.isFetching}
      dataSource={employees.data?.items ?? []} scroll={{ x: 560 }} options={{ reload: () => void reload() }}
      toolBarRender={() => [<Space key="filters" wrap>
        <Input.Search aria-label="查找外部员工" defaultValue={q} allowClear maxLength={120} placeholder="员工或外部标识" onSearch={(value) => set({ q: value })} />
        <Select aria-label="按部门筛选" value={department} placeholder="全部部门" allowClear showSearch optionFilterProp="label" style={{ minWidth: 130 }}
          options={departments.data?.map((node) => ({ value: node.id, label: deptLabel(node) }))} onChange={(value) => set({ department: value })} />
        <Select aria-label="按绑定状态筛选" value={status} placeholder="全部状态" allowClear style={{ minWidth: 110 }}
          options={['pending', 'active', 'disabled'].map((value) => ({ value, label: labels[value] }))} onChange={(value) => set({ status: value })} />
      </Space>]}
      pagination={{ current: page, pageSize: limit, total: employees.data?.total ?? 0, showSizeChanger: true,
        showQuickJumper: true, pageSizeOptions: [20, 50, 100], onChange: (current, size) => set({ page: String(current), size: String(size) }) }} />
    {selected && <BindingDrawer key={selected.id} context={context} member={selected} workspace={workspace}
      close={() => setSelected(undefined)} refresh={reload} />}
  </>;
}

function BindingDrawer({ context, member, workspace, close, refresh }: {
  context: PageContext; member: Member; workspace: number; close: () => void; refresh: () => Promise<void>;
}) {
  const [form] = Form.useForm<BindForm>();
  const selected = Form.useWatch('user_id', form) ?? member.user_id;
  const roleIds = Form.useWatch('role_ids', form) ?? member.role_ids;
  const [q, setQ] = useState('');
  const { message, modal } = App.useApp();
  const users = useQuery({ queryKey: ['im', workspace, 'local-users', q],
    queryFn: ({ signal }) => context.api<Employee[]>(`/system/users?limit=50&status=active${q.trim() ? `&q=${encodeURIComponent(q.trim())}` : ''}`, { signal }) });
  const user = useQuery({ queryKey: ['im', workspace, 'user', selected], enabled: Boolean(selected),
    queryFn: ({ signal }) => context.api<Employee>(`/system/users/${selected}`, { signal }) });
  const roles = useQuery({ queryKey: ['im', workspace, 'local-roles', user.data?.role_ids], enabled: Boolean(user.data),
    queryFn: ({ signal }) => Promise.all((user.data?.role_ids ?? []).map((id) => context.api<Role>(`/system/roles/${id}`, { signal }))) });
  const permitted = roles.data?.filter((role) => role.is_active !== false && !role.deleted_at) ?? [];
  const scope = (Object.keys(dataScopes) as DataScope[]).find((value) => permitted.some((role) => role.data_scope === value && roleIds.includes(role.id)));
  const accounts = new Map([...(users.data ?? []), ...(user.data ? [user.data] : [])].filter((item) => item.dept_id != null)
    .map((item) => [item.id, item.display_name || item.username]));
  return <DrawerForm form={form} title={`绑定 ${member.name}`} open width={520} scrollToFirstError
    initialValues={{ user_id: member.user_id, role_ids: member.role_ids }} drawerProps={{ destroyOnHidden: true }}
    onOpenChange={(open) => {
      if (!open && form.isFieldsTouched()) modal.confirm({ title: '放弃未保存的绑定？', onOk: close });
      else if (!open) close();
    }} onFinish={async (values) => {
      if (!scope) return false;
      try {
        await context.api(`/im/employees/${member.id}/activate`, { method: 'POST', body: { ...values, data_scope: scope } });
        await refresh(); void message.success('绑定已激活'); close(); return true;
      } catch (failure) { void message.error(errorMessage(failure)); return false; }
    }}>
    {(roles.error || users.error || user.error) && <Alert showIcon type="error" message={errorMessage(roles.error ?? users.error ?? user.error)} />}
    <Form.Item label="本地账号" name="user_id" rules={[{ required: true }]}>
      <Select showSearch filterOption={false} onSearch={(value) => setQ(value.slice(0, 120))} loading={users.isFetching || user.isFetching}
        options={[...accounts].map(([value, label]) => ({ value, label }))} onChange={() => form.setFieldValue('role_ids', [])} />
    </Form.Item>
    <Form.Item label="授权角色" name="role_ids" rules={[{ required: true, type: 'array', min: 1 }]}>
      <Select mode="multiple" loading={roles.isFetching} options={permitted.map((role) => ({ value: role.id,
        label: `${role.name} · ${dataScopes[role.data_scope]}` }))} />
    </Form.Item>
    <Descriptions size="small" items={[{ label: '数据范围', children: scope ? dataScopes[scope] : '请先选择角色' }]} />
  </DrawerForm>;
}

function ImHistory({ context, workspace }: { context: PageContext; workspace: number }) {
  const [filter, setFilter] = useSearchParams();
  const [chosen, choose] = useState<number>();
  const { message } = App.useApp();
  const cache = useQueryClient();
  const query = new URLSearchParams();
  for (const key of ['kind', 'q', 'status', 'from', 'to']) {
    const value = filter.get(`im.${key}`);
    if (value) query.set(key, value);
  }
  const page = Number(filter.get('im.page')) || 1;
  const size = Number(filter.get('im.size')) || 20;
  query.set('offset', String((page - 1) * size));
  query.set('limit', String(size));
  const list = useQuery({ queryKey: ['im', workspace, 'history', query.toString()],
    queryFn: ({ signal }) => context.api<List<History>>(`/im/history?${query}`, { signal }) });
  const detail = useQuery({ queryKey: ['im', workspace, 'history-detail', chosen], enabled: chosen !== undefined,
    queryFn: ({ signal }) => context.api<History>(`/im/history/${chosen}`, { signal }) });
  const deliveryStatus = detail.data?.delivery_status;
  const mutate = useMutation<HistoryAction, Error, string>({
    mutationFn: (path) => path === 'replay' || path === 'shadow'
      ? context.api<{ report_id: number; status: string }>('/im/replay', { method: 'POST', body: { mode: path } })
      : context.api<{ refresh_status: string } | { delivery_status: string }>(path, { method: 'POST' }),
    onSuccess: (result) => {
      if ('report_id' in result) { choose(result.report_id); void message.info(result.status === 'passed' ? '评测达到门槛' : '评测未达门槛'); }
      else if ('refresh_status' in result) void message.info(`原卡回执${labels[result.refresh_status] ?? result.refresh_status}`);
      else void message.info(`原卡投递${labels[result.delivery_status] ?? result.delivery_status}`);
    },
    onError: (failure) => { void message.error(errorMessage(failure)); },
    onSettled: () => cache.invalidateQueries({ queryKey: ['im', workspace] }),
  });
  function select(values: Record<string, string | undefined>) {
    setFilter((previous) => {
      const next = new URLSearchParams(previous);
      next.delete('im.page');
      for (const [key, value] of Object.entries(values)) if (value) next.set(`im.${key}`, value); else next.delete(`im.${key}`);
      return next;
    }, { replace: true });
  }
  return <>
    {list.error && <Alert showIcon type="error" message={errorMessage(list.error)} />}
    <ProTable<History> rowKey="id" search={false} dataSource={list.data?.items ?? []} loading={list.isFetching}
      options={{ reload: () => void list.refetch() }} scroll={{ x: 580 }} columns={[
        { title: '记录', dataIndex: 'title', ellipsis: true },
        { title: '类型', render: (_value, row) => labels[row.kind] ?? row.kind },
        { title: '状态', render: (_value, row) => showStatus(row.status) },
        { title: '时间', render: (_value, row) => displayTime(row.created_at), responsive: ['sm'] },
        { title: '操作', valueType: 'option', fixed: 'right', render: (_value, row) => <Button type="link" onClick={() => choose(row.id)}>查看</Button> },
      ]} toolBarRender={() => [<Space key="filters" wrap>
        <Input.Search aria-label="查找历史" placeholder="查找记录" allowClear defaultValue={filter.get('im.q') ?? ''} onSearch={(q) => select({ q })} />
        <Select aria-label="筛选历史类型" value={filter.get('im.kind') ?? undefined} placeholder="全部类型" allowClear style={{ minWidth: 115 }}
          options={['provider', 'sync', 'binding', 'delivery', 'receipt', 'replay', 'sandbox'].map((value) => ({ value, label: labels[value] }))}
          onChange={(kind) => select({ kind })} />
        <Select aria-label="筛选历史状态" value={filter.get('im.status') ?? undefined} placeholder="全部状态" allowClear style={{ minWidth: 115 }}
          options={['succeeded', 'failed', 'expired', 'uncertain', 'awaiting_code', 'refreshed', 'passed'].map((value) => ({ value, label: labels[value] }))}
          onChange={(status) => select({ status })} />
        <DatePicker.RangePicker onChange={(dates) => select({ from: dates?.[0]?.startOf('day').toISOString(), to: dates?.[1]?.endOf('day').toISOString() })} />
        <Button loading={mutate.isPending} onClick={() => mutate.mutate('replay')}>运行历史回放</Button>
        <Button loading={mutate.isPending} onClick={() => mutate.mutate('shadow')}>运行影子评测</Button>
      </Space>]} pagination={{ current: page, pageSize: size, total: list.data?.total ?? 0, showSizeChanger: true,
        pageSizeOptions: [20, 50, 100], onChange: (next, length) => select({ page: String(next), size: String(length) }) }} />
    <Drawer title={detail.data?.title ?? '历史详情'} open={chosen !== undefined} width={720} onClose={() => choose(undefined)} loading={detail.isFetching}>
      {detail.error && <Alert showIcon type="error" message={errorMessage(detail.error)} />}
      {detail.data && <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Descriptions column={1} items={[
          { label: '状态', children: showStatus(detail.data.status) },
          ...(deliveryStatus && deliveryStatus !== detail.data.status
            ? [{ label: '投递当前状态', children: showStatus(deliveryStatus) }] : []),
          { label: '时间', children: displayTime(detail.data.created_at) },
          { label: '操作人编号', children: detail.data.actor_id ?? '系统' },
        ]} />
        <HistoryData values={detail.data.detail} />
        {detail.data.kind === 'receipt' && detail.data.status === 'failed' && typeof detail.data.detail.receipt_id === 'number'
          && <Button loading={mutate.isPending} onClick={() => mutate.mutate(`/im/receipts/${detail.data?.detail.receipt_id}/refresh`)}>重试原卡刷新</Button>}
        {deliveryStatus && (['failed', 'awaiting_code'].includes(deliveryStatus)
          || (deliveryStatus === 'review_required' && typeof detail.data.detail.replaces_id === 'number'))
          && typeof detail.data.detail.card_id === 'number'
          && <Button loading={mutate.isPending} onClick={() => mutate.mutate(`/im/deliveries/${detail.data?.detail.card_id}/retry`)}>重试原卡投递</Button>}
      </Space>}
    </Drawer>
  </>;
}

export function HistoryData({ values }: { values: Record<string, unknown> }) {
  return <Descriptions column={1} size="small" bordered items={Object.entries(values).map(([key, value]) => ({
    key, label: ({ before: '变更前', after: '变更后', summary: '评测摘要', cases: '评测明细', dataset: '输入材料',
      observations_sha256: '观察快照摘要', expert_sha256: '专家对照摘要', first_rule: '首次规则', submit_rule: '提交时规则',
      employees: '员工数', departments: '部门数', disabled: '停用成员数', mode: '评测模式',
      total: '总单数', false_triggers: '误触发', duplicate_executions: '重复误执行', stale_executions: '过期误执行',
      agreement_rate: '方向一致率', groups: '对照组', direction: '建议方向', expert_direction: '专家方向',
      simulation_accepted: '模拟接受次数', blocked: '拦截', note: '说明' } as Record<string, string>)[key] ?? key,
    children: key === 'cases' && value && typeof value === 'object' ? <Collapse size="small" items={Object.entries(value).map(([id, row]) => ({
      key: id, label: id, children: <HistoryValue value={row} />,
    }))} /> : <HistoryValue value={value} percent={key === 'agreement_rate'} />,
  }))} />;
}

function HistoryValue({ value, percent = false }: { value: unknown; percent?: boolean }) {
  if (Array.isArray(value)) return value.some((entry) => entry && typeof entry === 'object')
    ? <Collapse size="small" items={value.map((entry, index) => ({
      key: String(index), label: `记录 ${index + 1}`, children: <HistoryValue value={entry} />,
    }))} /> : value.join('、');
  if (value && typeof value === 'object') return <HistoryData values={value as Record<string, unknown>} />;
  return percent && typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : String(value ?? '—');
}

function CardPreviews() {
  const [status, setStatus] = useState<Record<string, string>>({});
  return <Space wrap align="start" size="middle">{platformNames.map((platform) => <Card key={platform}
    title={`${platforms[platform]} · 聊天窗预览`} size="small" style={{ maxWidth: '100%', width: 300 }}>
    <Space direction="vertical">
      <Typography.Text strong>交期承诺待拍板</Typography.Text>
      <Typography.Text type="secondary">销售订单 HX-预览-01</Typography.Text>
      {status[platform] ? <Alert showIcon type="success" message={status[platform]} /> : <Space wrap>
        <Button type="primary" size="small" onClick={() => setStatus({ ...status, [platform]: '批准回执预览' })}>批准生效</Button>
        {platform === 'feishu' ? <><Tag>驳回填理由</Tag><Tag>特批选日期</Tag></> : <Tag>在端内填写理由或选择到期日</Tag>}
      </Space>}
      {status[platform] && <Button size="small" onClick={() => setStatus({ ...status, [platform]: '' })}>返回待处置卡片</Button>}
    </Space>
  </Card>)}</Space>;
}
