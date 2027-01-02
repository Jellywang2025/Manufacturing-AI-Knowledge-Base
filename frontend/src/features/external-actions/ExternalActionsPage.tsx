import { Alert, App, Button, Card, Descriptions, Input, Segmented, Select, Space, Tabs, Tag, Typography } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { errorMessage } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { ConnectorDetails, RunDetails, StepChain, VersionHistory, useAction } from './ActionDetails';
import { GrantEditor, RunEditor } from './ActionDialogs';
import { ConnectorEditor } from './ConnectorEditor';
import {
  dateEnd, dateLabel, idOf, modes, options, permissions, root, runColor, runStatus, titleOf,
  type Connector, type ConnectorDetail, type Control, type Grant, type Mode, type Page, type Run, type Template,
} from './api';
import './external-actions.css';

const grantStates = { active: '有效', revoked: '已撤销', expired: '已过期' };
const connectorStates = { enabled: '已启用', disabled: '待核验或停用', preview: '预览绑定' };

export function ExternalActionsPage({ context }: { context: PageContext }) {
  if (!context.workspace || context.wrongWorkspace) return <Alert showIcon type="warning" message="请选择可访问的企业工作空间" />;
  if (!context.allows(permissions.read)) return <Alert showIcon type="warning" message="当前账号无权查看外部动作" />;
  const scope = [context.workspace.id, context.profile.user_id, context.profile.data_scope,
    ...context.profile.permissions].join(':');
  return <Workbench key={scope} context={context} workspace={context.workspace.id} />;
}

function ControlBar({ context, value, refresh, history }: {
  context: PageContext; value: Control; refresh: () => void; history: () => void;
}) {
  const { modal } = App.useApp();
  const canChange = !context.profile.is_fde_admin && context.allows(permissions.breaker);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  async function change(next: Pick<Control, 'mode' | 'halted'>) {
    setSaving(true);
    setError(undefined);
    try {
      await context.api(root + '/control', { method: 'PUT', body: { ...next, version: value.version } });
      refresh();
    } catch (reason) {
      setError(errorMessage(reason));
      refresh();
    } finally {
      setSaving(false);
    }
  }

  return <>
    <Card size="small" className="external-actions-control">
      <div className="external-actions-control-row">
        <Space wrap>
          <Typography.Text strong>放权档位</Typography.Text>
          {canChange ? <Segmented<Mode> value={value.mode} disabled={saving} options={options(modes) as { value: Mode; label: string }[]}
            onChange={(mode) => {
              if (mode === 'controlled') modal.confirm({
                title: '切换到受控放行？', content: '有效额度覆盖的低风险动作在提交后将进入派发队列。',
                okText: '切换档位', onOk: () => change({ ...value, mode }),
              });
              else void change({ ...value, mode });
            }} /> : <Tag>{modes[value.mode]}</Tag>}
        </Space>
        <Space wrap>
          {value.halted && <Tag color="error">全局已熔断</Tag>}
          <Button onClick={history}>放权历史</Button>
          {canChange && <Button danger={!value.halted} type={value.halted ? 'default' : 'primary'}
            loading={saving} onClick={() => {
              if (!value.halted) void change({ ...value, halted: true });
              else modal.confirm({
                title: '解除全局熔断？', content: '已拦截步骤仍需人工拍板。',
                okText: '解除熔断', onOk: () => change({ ...value, halted: false }),
              });
            }}>{value.halted ? '解除全局熔断' : '一键全局熔断'}</Button>}
        </Space>
      </div>
    </Card>
    {error && <Alert type="error" showIcon message={error} />}
  </>;
}

function Workbench({ context, workspace }: { context: PageContext; workspace: number }) {
  const { api, profile, allows } = context;
  const fde = profile.is_fde_admin;
  const canSubmit = !fde && allows(permissions.submit);
  const canGrant = !fde && allows(permissions.approve);
  const canReconcile = !fde && allows(permissions.reconcile);
  const tabs = [
    { key: 'runs', label: '外部动作台账' }, { key: 'compensations', label: '异常补偿' },
    { key: 'connectors', label: '厂商连接器' },
    ...(canGrant ? [{ key: 'grants', label: '额度授权' }] : []),
  ];
  const [params, , setParams] = useOptionalSearch();
  const tab = tabs.find((item) => item.key === params.get('externalTab'))?.key ?? 'runs';
  const [revision, setRevision] = useState(0);
  const [editor, setEditor] = useState<'run' | 'grant' | 'connector'>();
  const [editingConnector, setEditingConnector] = useState<ConnectorDetail>();
  const [recovery, setRecovery] = useState<Run>();
  const refresh = () => setRevision((value) => value + 1);
  const control = useResource<Control>(api, root + '/control', revision, false, true);
  const templates = useResource<{ items: Template[] }>(api, root + '/templates', revision, false, true);
  const byKind = new Map(templates.value?.items.map((item) => [item.kind, item]));
  const prefix = `external.${workspace}.${tab}`;
  const page = Math.min(idOf(params.get(prefix + '.page')) ?? 1, 21_474_837);
  const sizeCandidate = idOf(params.get(prefix + '.size'));
  const size = sizeCandidate && [20, 50, 100].includes(sizeCandidate) ? sizeCandidate : 20;
  const status = params.get(prefix + '.status') ?? '';
  const keyword = (params.get(prefix + '.q') ?? '').slice(0, 120);
  const from = params.get(prefix + '.from') ?? '';
  const to = params.get(prefix + '.to') ?? '';
  const listQuery = new URLSearchParams({ limit: String(size), offset: String((page - 1) * size) });
  const visibleRows = tab === 'compensations' || tab === 'runs';
  if (visibleRows || keyword) listQuery.set('q', keyword);
  const statuses = tab === 'grants' ? grantStates : tab === 'connectors' ? connectorStates : runStatus;
  if (status && Object.hasOwn(statuses, status)) listQuery.set('status', status);
  if (tab === 'compensations' && !status) listQuery.set('status', 'compensation');
  if (/^\d{4}-\d{2}-\d{2}$/.test(from)) listQuery.set('from', from + 'T00:00:00+08:00');
  const end = dateEnd(to);
  if (end) listQuery.set('to', end);
  const expiresFrom = params.get(prefix + '.expires_from') ?? '';
  const expiresTo = params.get(prefix + '.expires_to') ?? '';
  if (tab === 'grants') {
    if (/^\d{4}-\d{2}-\d{2}$/.test(expiresFrom)) listQuery.set('expires_from', expiresFrom + 'T00:00:00+08:00');
    const expiryEnd = dateEnd(expiresTo);
    if (expiryEnd) listQuery.set('expires_to', expiryEnd);
  }
  const runs = useResource<Page<Run>>(api, tab === 'runs' || tab === 'compensations' ? `${root}/${tab}?${listQuery}` : null,
    revision, false, true);
  const connectors = useResource<Page<Connector>>(api, tab === 'connectors' ? `${root}/connectors?${listQuery}` : null,
    revision, false, true);
  const grants = useResource<Page<Grant>>(api, tab === 'grants' ? `${root}/grants?${listQuery}` : null, revision, false, true);
  const selectedRun = idOf(params.get('externalRun'));
  const selectedConnector = idOf(params.get('externalConnector'));
  const selectedGrant = idOf(params.get('externalGrant'));
  const grantDetail = useResource<Grant>(api, selectedGrant && canGrant ? `${root}/grants/${selectedGrant}` : null,
    revision, false, true);
  const grantCommand = useAction(api, refresh);
  const { modal } = App.useApp();

  function update(values: Record<string, string | undefined>) {
    const next = new URLSearchParams(params);
    for (const [key, value] of Object.entries(values)) {
      if (value !== undefined && value !== '') next.set(key, value);
      else next.delete(key);
    }
    setParams(next);
  }
  function selectTab(key: string) {
    update({ externalTab: key, externalRun: undefined, externalConnector: undefined, externalGrant: undefined });
  }
  function selectRun(id?: number) {
    update({ externalRun: id?.toString(), externalRunTab: undefined, externalRunEvent: undefined });
  }
  function selectConnector(id?: number) {
    update({ externalConnector: id?.toString(), externalConnectorTab: undefined, externalConnectorVersion: undefined });
  }
  const paging = {
    page, size, onPage: (index: number, count: number) => update({
      [prefix + '.page']: String(index), [prefix + '.size']: String(count),
    }),
  };
  const search = { keyword, onKeyword: (value: string) => update({ [prefix + '.q']: value, [prefix + '.page']: undefined }) };
  const filter = (field: string, value?: string) => update({ [prefix + '.' + field]: value, [prefix + '.page']: undefined });
  const errors = [control.error, templates.error, runs.error, connectors.error, grants.error, grantCommand.error];
  const ledger = visibleRows && !runs.pending && !runs.error ? runs.value : undefined;
  const ledgerResult = ledger ? [tab, revision, listQuery.toString()].join(':') : undefined;
  return <div className="page-stack external-actions" aria-busy={visibleRows ? runs.pending : undefined}
    data-ledger-result={ledgerResult} data-ledger-total={ledger?.total}>
    <div className="page-heading"><h1>受控外部动作</h1></div>
    {control.value && !control.error && <ControlBar context={context} value={control.value} refresh={refresh}
      history={() => update({ externalControlHistory: '1' })} />}
    {params.get('externalControlHistory') === '1' && <WorkbenchDrawer title="放权与熔断历史" onDismiss={() => {
      update({ externalControlHistory: undefined, externalControlRecord: undefined });
    }}>
      <VersionHistory<Control> api={api} path={root + '/control/history'} revision={revision}
        labels={{ halted: '熔断', released: '正常放权' }} statusLabels={{ halted: '已熔断', released: '正常放权' }}
        selection="externalControlRecord" fields={(record) => ({
          放权档位: modes[record.mode], 全局熔断: record.halted ? '已熔断' : '未熔断',
        })} />
    </WorkbenchDrawer>}
    <Tabs activeKey={tab} items={tabs} onChange={selectTab}
      tabBarExtraContent={tab === 'runs' && canSubmit ?
        <Button type="primary" disabled={!control.value || Boolean(control.error)}
          onClick={() => { setRecovery(undefined); setEditor('run'); }}>提交外部动作</Button> :
        tab === 'connectors' && fde ? <Button type="primary" onClick={() => setEditor('connector')}>新建连接器</Button> :
        tab === 'grants' && canGrant ? <Button type="primary"
          onClick={() => setEditor('grant')}>新增额度授权</Button> : null} />
    {errors.filter((item): item is string => Boolean(item)).map((error, index) => <Alert key={index} type="error"
      showIcon message={error} action={<Button onClick={refresh}>重新读取</Button>} />)}
    {visibleRows && <BusinessTable<Run> id="external-run-table" rowKey="id" loading={runs.pending} onRefresh={refresh}
      rows={runs.error ? [] : runs.value?.items ?? []}
      empty={tab === 'compensations' ? '暂无待核平的外部动作' : '暂无外部动作'}
      remote={{ ...paging, ...search, total: runs.error ? 0 : runs.value?.total ?? 0 }}
      toolbar={[
        tab === 'runs' && <Select key="status" aria-label="动作状态" value={status || undefined} placeholder="全部状态"
          options={options(runStatus)} allowClear
          onChange={(value: string | undefined) => update({ [prefix + '.status']: value, [prefix + '.page']: undefined })} />,
        <Input key="from" aria-label="开始日期" type="date" value={from}
          onChange={(event) => update({ [prefix + '.from']: event.target.value, [prefix + '.page']: undefined })} />,
        <Input key="to" aria-label="截止日期" type="date" value={to}
          onChange={(event) => update({ [prefix + '.to']: event.target.value, [prefix + '.page']: undefined })} />,
      ]}
      columns={[
        { title: '销售订单', width: 196, render: (_, row) => <Button type="link" onClick={() => selectRun(row.id)}
          data-ledger-result={ledger?.items.includes(row) ? ledgerResult : undefined}>{row.order_no}</Button> },
        { title: '分步链路', width: 360, render: (_, row) => <StepChain run={row} /> },
        { title: '状态', width: 104, render: (_, row) => <Tag color={runColor(row.status)}>{runStatus[row.status]}</Tag> },
        { title: '提交时间', width: 180, render: (_, row) => dateLabel(row.created_at) },
      ]} />}
    {tab === 'connectors' && <>
      <div className="external-actions-templates">
        {templates.value?.items.map((item) => <Card key={item.kind} size="small"
          title={item.name} extra={<Tag color={item.executable ? 'processing' : 'default'}>
            {item.executable ? '内置适配' : '模板'}
          </Tag>}>
          <Space size={[4, 6]} wrap>{item.actions.map((action) => <Tag key={action}>{titleOf(action)}</Tag>)}</Space>
        </Card>)}
      </div>
      <BusinessTable<Connector> id="external-connector-table" rowKey="id" loading={connectors.pending} onRefresh={refresh}
        rows={connectors.error ? [] : connectors.value?.items ?? []} empty="暂无已配置连接器"
        remote={{ ...paging, ...search, total: connectors.error ? 0 : connectors.value?.total ?? 0 }}
        toolbar={fde ? [<Select key="status" aria-label="连接器状态" placeholder="全部状态" allowClear
          value={status || undefined} options={options(connectorStates)} onChange={(value?: string) => filter('status', value)} />] : []}
        columns={[
          { title: '连接器名称', render: (_, row) => fde ? <Button type="link" onClick={() => selectConnector(row.id)}>{row.name}</Button> : row.name },
          { title: '平台', render: (_, row) => byKind.get(row.kind)?.name ?? row.kind },
          { title: '状态', render: (_, row) => <Tag color={row.enabled ? 'success' : 'default'}>
            {row.enabled ? '已启用' : byKind.get(row.kind)?.tier === 2 ? '预览绑定' : '待核验'}
          </Tag> },
          { title: '版本', dataIndex: 'version' },
        ]} />
    </>}
    {tab === 'grants' && <BusinessTable<Grant> id="external-grant-table" rowKey="id" loading={grants.pending} onRefresh={refresh}
      rows={grants.error ? [] : grants.value?.items ?? []}
      remote={{ ...paging, ...search, total: grants.error ? 0 : grants.value?.total ?? 0 }}
      toolbar={[
        <Select key="status" aria-label="授权状态" placeholder="全部状态" allowClear value={status || undefined}
          options={options(grantStates)} onChange={(value?: string) => filter('status', value)} />,
        <Input key="from" aria-label="授权登记开始" type="date" value={from} onChange={(event) => filter('from', event.target.value)} />,
        <Input key="to" aria-label="授权登记截止" type="date" value={to} onChange={(event) => filter('to', event.target.value)} />,
        <Input key="expires_from" aria-label="到期时间下限" type="date" value={expiresFrom} onChange={(event) => filter('expires_from', event.target.value)} />,
        <Input key="expires_to" aria-label="到期时间上限" type="date" value={expiresTo} onChange={(event) => filter('expires_to', event.target.value)} />,
      ]}
      columns={[
        { title: '动作', render: (_, row) => <Button type="link" onClick={() => update({ externalGrant: String(row.id) })}>
          {titleOf(row.action)}
        </Button> },
        { title: '单笔上限（元）', dataIndex: 'max_amount' },
        { title: '授权截止', render: (_, row) => dateLabel(row.expires_at) },
        { title: '状态', render: (_, row) => <Tag>{grantStates[row.status]}</Tag> },
        { title: '操作', render: (_, row) => row.status === 'active' && <Button type="link" onClick={() => modal.confirm({
          title: '撤销此额度授权？', okText: '撤销', onOk: () => grantCommand.send(`/grants/${row.id}/revoke`),
        })}>撤销</Button> },
      ]} />}
    {selectedGrant && canGrant && <WorkbenchDrawer title="额度授权详情" onDismiss={() => update({ externalGrant: undefined })}>
      {grantDetail.error ? <Alert type="error" showIcon message={grantDetail.error} /> : grantDetail.value &&
        <Descriptions column={1} items={[
          { key: 'action', label: '动作', children: titleOf(grantDetail.value.action) },
          { key: 'target', label: '连接器与版本', children: `${grantDetail.value.connector_id} / ${grantDetail.value.connector_version}` },
          { key: 'expires', label: '授权截止', children: dateLabel(grantDetail.value.expires_at) },
          { key: 'created', label: '登记时间', children: dateLabel(grantDetail.value.created_at) },
          { key: 'status', label: '授权状态', children: grantStates[grantDetail.value.status] },
          { key: 'revoked', label: '撤销时间', children: grantDetail.value.revoked_at ? dateLabel(grantDetail.value.revoked_at) : '—' },
        ]} />}
    </WorkbenchDrawer>}
    {selectedRun && editor !== 'run' && <RunDetails api={api} id={selectedRun} key={selectedRun} workspace={workspace} revision={revision}
      recover={canSubmit ? (row) => { setRecovery(row); setEditor('run'); } : undefined}
      mayReconcile={canReconcile} onDismiss={() => selectRun()} refresh={refresh} />}
    {selectedConnector && fde && editor !== 'connector' && <ConnectorDetails api={api} id={selectedConnector} key={selectedConnector}
      templates={templates.value?.items ?? []}
      revision={revision} onDismiss={() => selectConnector()} refresh={refresh}
      edit={(row) => { setEditingConnector(row); setEditor('connector'); }} />}
    {editor === 'connector' && fde && <ConnectorEditor api={api} templates={templates.value?.items ?? []} item={editingConnector}
      onClosed={() => { setEditor(undefined); setEditingConnector(undefined); }}
      onSaved={(id) => { refresh(); selectConnector(id); }} />}
    {editor === 'run' && canSubmit && <RunEditor api={api} templates={templates.value?.items ?? []}
      control={control.error ? undefined : control.value} recovery={recovery} orderNo={params.get('order_no') ?? undefined}
      close={() => { setEditor(undefined); setRecovery(undefined); }}
      saved={(row) => { refresh(); selectRun(row.id); }} />}
    {editor === 'grant' && canGrant && <GrantEditor api={api}
      templates={templates.value?.items ?? []} close={() => setEditor(undefined)} saved={refresh} />}
  </div>;
}
