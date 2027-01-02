import { Alert, App, Button, Descriptions, Input, List, Select, Space, Tag, Typography } from 'antd';
import { useState, type ReactNode } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useResource } from '../../lib/use-resource';
import {
  connectorStatus, dateEnd, dateLabel, eventStatus, idOf, modes, options, post, root, runColor, runStatus, stepStatus, titleOf,
  type ConnectorDetail, type History, type Page, type Run, type Template,
} from './api';

export function StepChain({ run }: { run: Run }) {
  return <div className="external-actions-chain" aria-label="动作步骤">
    {run.steps.map((step) => <Tag key={step.id}
      color={step.status === 'succeeded' ? 'success' : step.status === 'unknown' ? 'warning' : step.status === 'failed' ? 'error' : 'default'}>
      {titleOf(step.action)} · {stepStatus[step.status]}
    </Tag>)}
  </div>;
}

export function useAction(api: Api, refresh: () => void) {
  const { message } = App.useApp();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  async function send<T>(path: string, body?: object) {
    setPending(true);
    setError(undefined);
    try {
      const result = await post<T>(api, path, body);
      refresh();
      void message.success('操作已记录');
      return result;
    } catch (reason) {
      setError(errorMessage(reason));
      if (reason instanceof ApiError && [401, 403, 404, 409].includes(reason.status)) refresh();
      return undefined;
    } finally {
      setPending(false);
    }
  }
  return { pending, error, send };
}

export function VersionHistory<T>({ api, path, revision, labels, statusLabels, selection, connector, fields }: {
  api: Api; path: string; revision: number; labels: Record<string, string>; statusLabels: Record<string, string>;
  selection: string; connector?: boolean; fields: (record: T) => Record<string, ReactNode>;
}) {
  const [query, write, setQuery] = useOptionalSearch();
  const entry = idOf(query.get(selection));
  const page = idOf(query.get(selection + 'Page')) ?? 1;
  const status = query.get(selection + 'Status') ?? '';
  const from = query.get(selection + 'From') ?? '';
  const to = query.get(selection + 'To') ?? '';
  function filter(key: string, value: string | undefined) {
    const next = new URLSearchParams(query);
    next.delete(selection + 'Page');
    if (value) next.set(selection + key, value); else next.delete(selection + key);
    setQuery(next);
  }
  const params = new URLSearchParams({ limit: '20', offset: String((page - 1) * 20) });
  if (status) params.set('status', status);
  if (/^\d{4}-\d{2}-\d{2}$/.test(from)) params.set('from', from + 'T00:00:00+08:00');
  const end = dateEnd(to);
  if (end) params.set('to', end);
  const list = useResource<Page<History<T>>>(api, `${path}?${params}`, revision);
  const detail = useResource<History<T>>(api, entry ? `${path}/${entry}` : null, revision);
  const current = detail.value ? fields(detail.value.snapshot) : undefined;
  const before = detail.value?.before ? fields(detail.value.before) : undefined;
  return <>
    {list.error && <Alert type="error" showIcon message={list.error} />}
    <BusinessTable id={selection} rows={list.error ? [] : list.value?.items ?? []} rowKey="id" loading={list.pending} compact
      remote={{ page, size: 20, total: list.error ? 0 : list.value?.total ?? 0, fixedSize: true,
        onPage: (next) => write(selection + 'Page', String(next)) }}
      toolbar={[
        <Select key="status" aria-label="历史状态" allowClear placeholder="历史状态" value={status || undefined}
          options={options(statusLabels)} onChange={(value: string | undefined) => filter('Status', value)} />,
        <Input key="from" aria-label="历史开始日期" type="date" value={from} onChange={(event) => filter('From', event.target.value)} />,
        <Input key="to" aria-label="历史截止日期" type="date" value={to} onChange={(event) => filter('To', event.target.value)} />,
      ]}
      columns={[
        { title: '版本', dataIndex: 'version', width: 88 },
        { title: '变更', render: (_, row) => labels[row.event ?? row.status] ?? row.status },
        { title: '时间', render: (_, row) => dateLabel(row.created_at) },
        { title: '查看', render: (_, row) => <Button type="link" onClick={() => write(selection, String(connector ? row.version : row.id))}>
          查看记录
        </Button> },
      ]} />
    {entry && <WorkbenchDrawer title="变更详情" size="compare" onDismiss={() => write(selection)}>
      {detail.error ? <Alert showIcon type="error" message={detail.error} /> : current && <Descriptions column={1} size="small" bordered
        items={Object.entries(current).map(([key, value]) => ({
          key, label: key, children: <Space direction="vertical">
            {before?.[key] !== undefined && <Typography.Text type="secondary">变更前 · {before[key]}</Typography.Text>}
            <Typography.Text>当前 · {value}</Typography.Text>
          </Space>,
        }))} />}
    </WorkbenchDrawer>}
  </>;
}

export function RunDetails({ api, id, workspace, revision, mayReconcile, recover, onDismiss, refresh }: {
  api: Api; id: number; workspace: number; revision: number; mayReconcile: boolean;
  recover?: (row: Run) => void; onDismiss: () => void; refresh: () => void;
}) {
  const [params, write] = useOptionalSearch();
  const showHistory = params.get('externalRunTab') === 'history';
  const detail = useResource<Run>(api, `${root}/runs/${id}`, revision, false, true);
  const commands = useAction(api, refresh);
  const row = detail.error ? undefined : detail.value;
  const stopUrl = `/business/inbox?workspace=${workspace}&proposal=${row?.proposal_id}`;
  const evaluation = row?.evaluation;
  const outstanding = row?.steps.filter((step) => step.status !== 'succeeded') ?? [];
  return <WorkbenchDrawer title={row ? `外部动作 · ${row.order_no}` : '外部动作详情'} onDismiss={onDismiss}>
    {detail.error && <Alert type="error" showIcon message={detail.error} />}
    {detail.pending && <Typography.Text>正在读取动作回执</Typography.Text>}
    {row && <Space direction="vertical" size="large" className="external-actions-stack">
      <Descriptions size="small" column={2} items={[
        { key: 'order', label: '销售订单', children: row.order_no },
        { key: 'amount', label: '订单金额（元）', children: row.amount ?? evaluation?.facts?.amount ?? '缺少证据' },
        { key: 'contract', label: '关联原单', children: row.contract_no
          ? <a href={`/knowledge/contracts?workspace=${workspace}&contract_no=${encodeURIComponent(row.contract_no)}`}>{row.contract_no}</a>
          : evaluation?.facts?.contract_no ?? '缺少证据' },
        { key: 'mode', label: '提交档位', children: modes[row.mode] },
        { key: 'status', label: '状态', children: <Tag color={runColor(row.status)}>{runStatus[row.status]}</Tag> },
      ]} />
      {row.stop_reason && <Alert type="warning" showIcon message={row.stop_reason}
        action={row.proposal_id ? <Button type="link" href={stopUrl}>前往待我拍板</Button> : undefined} />}
      {evaluation && <Descriptions size="small" column={1} items={[
        ...(evaluation.as_of ? [{ key: 'asof', label: '回放截止', children: dateLabel(evaluation.as_of) }] : []),
        { key: 'evaluation', label: '评估结果', children: evaluation.message ?? evaluation.reason ??
          (evaluation.decision === 'eligible' ? '满足自动放行条件' : '待人工拍板') },
        ...(evaluation.comparison ? [{ key: 'comparison', label: '人工对照', children: evaluation.comparison.status === 'pending'
          ? '尚无同一原单版本的人工处置' : evaluation.comparison.decision === 'approved' ? '人工批准' : '人工驳回' }] : []),
      ]} />}
      <Space>
        <Button type={showHistory ? 'default' : 'primary'} onClick={() => write('externalRunTab')}>步骤回执</Button>
        <Button type={showHistory ? 'primary' : 'default'} onClick={() => write('externalRunTab', 'history')}>动作历史</Button>
        {recover && (row.can_recover ?? (['stop', 'compensation'].includes(row.status) && outstanding.length > 0
          && outstanding.every((step) => ['pending', 'failed'].includes(step.status) && !step.receipt_no)))
          && <Button onClick={() => recover(row)}>重新核算待派发步骤</Button>}
      </Space>
      {showHistory ? <VersionHistory<Run> api={api} path={`${root}/runs/${id}/history`} revision={revision}
        labels={eventStatus} statusLabels={runStatus} selection="externalRunEvent"
        fields={(record) => ({ 状态: runStatus[record.status], 步骤: record.steps.map((step) =>
          [titleOf(step.action), stepStatus[step.status], step.receipt_no, step.error].filter(Boolean).join(' · ')).join(' / ') })} />
        : <List bordered dataSource={row.steps} renderItem={(step) => <List.Item>
          <Space direction="vertical" className="external-actions-stack">
            <Space wrap><Typography.Text strong>{titleOf(step.action)}</Typography.Text><Tag>{stepStatus[step.status]}</Tag></Space>
            <Descriptions size="small" column={1} items={[
              { key: 'external', label: '外部单号', children: step.external_no ?? '待登记' },
              { key: 'receipt', label: '回执号', children: step.receipt_no ?? '待确认' },
              ...(step.owner_id ? [{ key: 'owner', label: '责任人', children: step.owner_name ?? String(step.owner_id) }] : []),
            ]} />
            {step.error && <Alert showIcon type="warning" message={step.error} />}
            {mayReconcile && (row.status === 'compensation' || (row.status === 'stop' && step.reviewing_absence))
              && ['failed', 'unknown'].includes(step.status) && <Space>
              <Button type="primary" loading={commands.pending} onClick={() => {
                void commands.send(`/runs/${id}/steps/${step.id}/reconcile`, { version: row.version, action: 'check' });
              }}>{row.status === 'stop' ? '撤回拍板并重新查证' : '按单号查证'}</Button>
              {row.status === 'compensation' && (step.can_retry ?? step.status === 'failed') &&
                <Button disabled={commands.pending} onClick={() => {
                  void commands.send(`/runs/${id}/steps/${step.id}/reconcile`, { version: row.version, action: 'retry' });
                }}>补办此步骤</Button>}
            </Space>}
          </Space>
        </List.Item>} />}
      {commands.error && <Alert showIcon type="error" message={commands.error} />}
    </Space>}
  </WorkbenchDrawer>;
}

export function ConnectorDetails({ api, id, revision, templates, onDismiss, edit, refresh }: {
  api: Api; id: number; revision: number; templates: Template[]; onDismiss: () => void;
  edit: (record: ConnectorDetail) => void; refresh: () => void;
}) {
  const [params, write] = useOptionalSearch();
  const showHistory = params.get('externalConnectorTab') === 'history';
  const detail = useResource<ConnectorDetail>(api, `${root}/connectors/${id}`, revision, false, true);
  const commands = useAction(api, refresh);
  const { modal } = App.useApp();
  const row = detail.error ? undefined : detail.value;
  const tier = templates.find((item) => item.kind === row?.kind)?.tier;
  return <WorkbenchDrawer title={row?.name ?? '连接器详情'} onDismiss={onDismiss}>
    {detail.error && <Alert type="error" showIcon message={detail.error} />}
    {detail.pending && <Typography.Text>正在读取连接器</Typography.Text>}
    {row && <Space direction="vertical" className="external-actions-stack" size="large">
      <Space wrap>
        <Tag color={row.enabled ? 'success' : 'default'}>{row.enabled ? '已启用' : tier === 2 ? '预览绑定' : '已停用'}</Tag>
        <Button disabled={commands.pending} onClick={() => edit(row)}>编辑配置</Button>
        {tier === 2
          ? <Button type="primary" loading={commands.pending} onClick={() => {
            void commands.send(`/connectors/${id}/bind`, { version: row.version });
          }}>绑定模板</Button>
          : tier === 1 && <Button type="primary" loading={commands.pending} onClick={() => {
            void commands.send(`/connectors/${id}/verify`, { version: row.version });
          }}>核验并启用</Button>}
        {row.enabled && <Button danger disabled={commands.pending} onClick={() => modal.confirm({
          title: '停用该连接器？', okText: '停用', onOk: () => commands.send(`/connectors/${id}/disable`, { version: row.version }),
        })}>停用</Button>}
      </Space>
      {commands.error && <Alert type="error" showIcon message={commands.error} />}
      <Space>
        <Button type={showHistory ? 'default' : 'primary'} onClick={() => write('externalConnectorTab')}>当前配置</Button>
        <Button type={showHistory ? 'primary' : 'default'} onClick={() => write('externalConnectorTab', 'history')}>配置历史</Button>
      </Space>
      {showHistory
        ? <VersionHistory<ConnectorDetail> api={api} path={`${root}/connectors/${id}/history`} revision={revision}
            labels={connectorStatus} statusLabels={connectorStatus} selection="externalConnectorVersion" connector
            fields={(record) => ({ 名称: record.name, 状态: record.enabled ? '已启用' : '已停用',
              ...Object.fromEntries(Object.entries(record.settings).map(([key, value]) => [key, JSON.stringify(value)])) })} />
        : <Descriptions size="small" column={1} bordered items={Object.entries(row.settings).map(([key, value]) => ({
          key, label: key, children: typeof value === 'object' && value
            ? <List size="small" dataSource={Object.entries(value)} renderItem={([origin, target]) => <List.Item>
              {origin} → {String(target)}
            </List.Item>} /> : String(value),
        }))} />}
    </Space>}
  </WorkbenchDrawer>;
}
