import { Alert, App, Button, Card, Descriptions, Form, Input, Popconfirm, Space, Spin, Tabs, Tag } from 'antd';
import { lazy, Suspense, useEffect, useState } from 'react';
import { WorkbenchDrawer, GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { AssetLedger } from './AssetLedger';
import {
  actionNames, dateLabel, metricNames, operatorNames, phaseNames, riskNames, rulesPath, statusNames,
  type Activation, type AssetDetail, type AssetEvent, type AssetEventDetail, type AssetVersion, type Content, type OrderException,
} from './api';

const Diff = lazy(async () => ({ default: (await import('../../components/diff/ChangeDiff')).ChangeDiff }));
export const draftStatuses = ['draft', 'pending', 'returned', 'declined', 'active', 'disabled'];

export function ContentDetails({ content }: { content: Content }) {
  if ('steps' in content) return <ol className="rule-detail-content">
    {content.steps.map((step, index) => <li key={index}>
      <h4>{phaseNames[step.phase]} · {step.title}</h4>
      <p>{step.instruction}</p>
      <p><strong>技能模板</strong> {step.skill_template}</p>
    </li>)}
  </ol>;
  return <>
    <p>{content.action === 'trigger' ? '触发提案' : '仅观察'} · {content.level === 'high' ? '高危' : '普通'}</p>
    <ol className="rule-detail-content">
      {content.groups.map((group, index) => <li key={index}>
        {group.map(({ metric, operator, threshold }) =>
          `${metricNames[metric]} ${operatorNames[operator]} ${typeof threshold === 'boolean' ? (threshold ? '是' : '否') : threshold}`
        ).join('，且 ')}
      </li>)}
    </ol>
  </>;
}

function Comparison({ api, path, before, after, close }: {
  api: Api; path: string; before: number; after: number; close: () => void;
}) {
  const resource = useResource<{ before: AssetVersion; after: AssetVersion }>(
    api, `${path}/diff?before=${before}&after=${after}`, 0, false, true,
  );
  const values = resource.value;
  const text = ({ title, summary, content }: AssetVersion) => JSON.stringify({ 名称: title, 摘要: summary, 内容: content }, null, 2);
  return <WorkbenchDrawer size="compare" title="版本对比" onDismiss={close}>
    {resource.error ? <Alert type="error" showIcon message={resource.error} />
      : values ? <Suspense fallback={<Spin />}><Diff
        before={text(values.before)} after={text(values.after)} beforeTitle={`版本 ${before}`} afterTitle={`版本 ${after}`} />
      </Suspense> : <Spin aria-label="正在读取版本差异" />}
  </WorkbenchDrawer>;
}

function VersionHistory({ api, path, assetId, workspaceId, revision, refresh }: {
  api: Api; path: string; assetId: number; workspaceId: number; revision: number; refresh: () => void;
}) {
  const [chosen, choose] = useState<number[]>([]);
  const [compare, showCompare] = useState(false);
  const [view, viewVersion] = useState<number>();
  const detail = useResource<AssetVersion>(api, view ? `${path}/versions/${view}` : null, revision, false, true);
  const ordered = [...chosen].sort((left, right) => left - right);
  return <>
    <AssetLedger<AssetVersion> api={api} name={`asset-${assetId}-versions`} workspaceId={workspaceId}
      path={`${path}/versions`} revision={revision} refresh={refresh} filterActor
      toolbar={[<Button key="compare" disabled={chosen.length !== 2} onClick={() => showCompare(true)}>对比所选版本</Button>]}
      selection={{
        selectedRowKeys: chosen, preserveSelectedRowKeys: true,
        onChange: (ids) => choose(ids.map(Number).slice(-2)),
      }}
      columns={[
        { title: '版本', render: (_, row) => <Button type="link" onClick={() => viewVersion(row.version)}>版本 {row.version}</Button> },
        { title: '名称', dataIndex: 'title' },
        { title: '操作人', render: (_, row) => `账号 ${row.actor_id}` },
        { title: '保存时间', renderText: (value: string) => dateLabel(value), dataIndex: 'created_at' },
      ]}
      rowKey={(row) => row.version} />
    {compare && ordered.length === 2 && <Comparison api={api} path={path}
      before={ordered[0]} after={ordered[1]} close={() => showCompare(false)} />}
    {view !== undefined && <WorkbenchDrawer title={`版本 ${view}`} onDismiss={() => viewVersion(undefined)}>
      {detail.error ? <Alert type="error" showIcon message={detail.error} /> : detail.value ? <>
        <h3>{detail.value.title}</h3><p>{detail.value.summary}</p><ContentDetails content={detail.value.content} />
      </> : <Spin aria-label="正在读取版本" />}
    </WorkbenchDrawer>}
  </>;
}

function EventHistory({ api, path, assetId, workspaceId, revision, refresh }: {
  api: Api; path: string; assetId: number; workspaceId: number; revision: number; refresh: () => void;
}) {
  const [selected, select] = useState<number>();
  const resource = useResource<AssetEventDetail>(api, selected ? `${path}/events/${selected}` : null, revision, false, true);
  const event = resource.error ? undefined : resource.value;
  return <>
    <AssetLedger<AssetEvent> api={api} name={`asset-${assetId}-events`} workspaceId={workspaceId}
      path={`${path}/events`} revision={revision} refresh={refresh} filterActor
      statuses={draftStatuses} columns={[
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => select(row.id)}>
          {actionNames[row.action] ?? row.action}
        </Button> },
        { title: '版本', dataIndex: 'version' },
        { title: '意见', dataIndex: 'reason', ellipsis: true },
        { title: '操作人', render: (_, row) => `账号 ${row.actor_id}` },
        { title: '时间', renderText: (value: string) => dateLabel(value), dataIndex: 'created_at' },
      ]} />
    {selected !== undefined && <WorkbenchDrawer title="操作记录详情" onDismiss={() => select(undefined)}>
      {resource.error ? <Alert type="error" showIcon message={resource.error} /> : event ? <>
        <Descriptions size="small" column={1} items={[
          { key: 'action', label: '操作', children: actionNames[event.action] ?? event.action },
          { key: 'status', label: '状态', children: statusNames[event.status] ?? event.status },
          { key: 'version', label: '版本', children: event.version },
          { key: 'actor', label: '操作人', children: `账号 ${event.actor_id}` },
          { key: 'time', label: '时间', children: dateLabel(event.created_at) },
          { key: 'reason', label: '处置意见', children: <span className="rule-event-reason">{event.reason ?? '—'}</span> },
        ]} />
        <h3>{event.snapshot.title}</h3><p>{event.snapshot.summary}</p>
        <ContentDetails content={event.snapshot.content} />
      </> : <Spin aria-label="正在读取操作记录" />}
    </WorkbenchDrawer>}
  </>;
}

function ReturnForm({ action, close, apply }: {
  action: 'return' | 'decline'; close: () => void; apply: (reason?: string) => Promise<void>;
}) {
  const [error, setError] = useState<string>();
  return <GuardedDrawerForm<{ reason?: string }> title={actionNames[action]} onClosed={close}
    submitter={{ searchConfig: { submitText: '确认', resetText: '取消' } }}
    onFinish={async ({ reason }) => {
      setError(undefined);
      try { await apply(reason?.trim() || undefined); return true; } catch (failure) {
        setError(errorMessage(failure));
        return false;
      }
    }}>
    {error && <Alert type="error" showIcon message={error} />}
    <Form.Item name="reason" label="处置意见"><Input.TextArea rows={3} maxLength={500} /></Form.Item>
  </GuardedDrawerForm>;
}

type AssetSnapshot = Pick<AssetDetail, 'id' | 'version' | 'status' | 'active_version'>;
type Confirmation = { action: 'return' | 'decline'; snapshot: AssetSnapshot }
  | { action: 'disable'; snapshot: AssetSnapshot };

function capture({ id, version, status, active_version }: AssetDetail): AssetSnapshot {
  return { id, version, status, active_version };
}

export function AssetDetails({ api, id, workspaceId, revision, refresh, fde, canDecide, edit, close }: {
  api: Api; id: number; workspaceId: number; revision: number; refresh: () => void; fde: boolean; canDecide: boolean;
  edit: (asset: AssetDetail) => void; close: () => void;
}) {
  const path = `${rulesPath}/${id}`;
  const asset = useResource<AssetDetail>(api, path, revision, false, true);
  const data = asset.error ? undefined : asset.value;
  const operation = useMutation();
  const { message } = App.useApp();
  const [confirmation, setConfirmation] = useState<Confirmation>();
  const snapshot = confirmation?.snapshot;
  const changed = Boolean(snapshot && (asset.error || (data && (
    data.id !== snapshot.id || data.version !== snapshot.version
    || data.status !== snapshot.status || data.active_version !== snapshot.active_version
  ))));
  const current = data && !changed ? confirmation : undefined;
  const alternate = current && current.action !== 'disable' ? current : undefined;
  const disable = current?.action === 'disable' ? current : undefined;
  useEffect(() => {
    if (changed) {
      setConfirmation(undefined);
      void message.warning('资产版本或状态已变化，请重新核对');
    }
  }, [changed, message]);
  const canEdit = fde && data?.source === 'factory' && data.status !== 'pending';
  const mayDisable = data?.source === 'factory' && data.status !== 'disabled'
    && ((fde && data.active_version === null) || canDecide);
  const pending = data?.status === 'pending' && canDecide;
  async function change(target: AssetSnapshot, action: Activation | 'submit' | 'disable', reason?: string) {
    const decision = action !== 'submit' && action !== 'disable';
    const body: { version: number; action?: Activation; reason?: string; expected_status?: string } = {
      version: target.version,
    };
    if (decision) {
      body.action = action;
      body.reason = reason;
    } else if (action === 'disable') {
      body.expected_status = target.status;
    }
    try {
      await api(`${rulesPath}/${target.id}/${decision ? 'decisions' : action}`, {
        method: 'POST', body,
      });
      refresh();
      void message.success(actionNames[action]);
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403, 404, 409].includes(failure.status)) refresh();
      throw failure;
    }
  }
  return <WorkbenchDrawer title={data?.title ?? '规则与指导书详情'} onDismiss={close}>
    {asset.error ? <Alert type="error" showIcon message={asset.error} /> : data ? <>
      <Descriptions size="small" column={1} items={[
        { key: 'status', label: '状态', children: <Tag>{statusNames[data.status]}</Tag> },
        { key: 'risk', label: '目标对象', children: riskNames[data.object_type] },
        { key: 'version', label: '查看版本', children: data.version },
        { key: 'active', label: '生效版本', children: data.active_version ?? '未启用' },
        { key: 'summary', label: '摘要', children: data.summary },
      ]} />
      {operation.result.error && <Alert type="error" showIcon message={operation.result.error} />}
      <Space wrap className="rule-detail-actions">
        {canEdit && <Button onClick={() => edit(data)}>编辑草案</Button>}
        {fde && data.status === 'draft' && <Button type="primary" disabled={operation.pending}
          onClick={() => void operation.run(() => change(data, 'submit'), '已提交待激活')}>提交待激活</Button>}
        {pending && <>
          <Button type="primary" disabled={operation.pending}
            onClick={() => void operation.run(() => change(data, 'activate'), '已启用')}>激活启用</Button>
          <Button disabled={operation.pending}
            onClick={() => setConfirmation({ action: 'decline', snapshot: capture(data) })}>暂不启用</Button>
          <Button disabled={operation.pending}
            onClick={() => setConfirmation({ action: 'return', snapshot: capture(data) })}>退回微调</Button>
        </>}
        {mayDisable && <Popconfirm title="确认停用此资产？" okText="停用" cancelText="取消"
          open={Boolean(disable)} destroyOnHidden
          onOpenChange={(open) => setConfirmation((prior) => {
            if (open) return { action: 'disable', snapshot: capture(data) };
            return prior?.action === 'disable' ? undefined : prior;
          })}
          onConfirm={() => {
            if (disable) return operation.run(() => change(disable.snapshot, 'disable'), '已停用');
          }}>
          <Button danger disabled={operation.pending}>停用</Button>
        </Popconfirm>}
      </Space>
      <Tabs items={[
        { key: 'content', label: '内容', children: <ContentDetails content={data.content} /> },
        { key: 'versions', label: '版本历史', children: <VersionHistory api={api} path={path} assetId={id}
          workspaceId={workspaceId} revision={revision} refresh={refresh} /> },
        { key: 'events', label: '操作历史', children: <EventHistory api={api} path={path} assetId={id}
          workspaceId={workspaceId} revision={revision} refresh={refresh} /> },
      ]} />
      {alternate && <ReturnForm action={alternate.action}
        apply={(reason) => change(alternate.snapshot, alternate.action, reason)}
        close={() => setConfirmation((prior) => prior === alternate ? undefined : prior)} />}
    </> : <Spin aria-label="正在读取详情" />}
  </WorkbenchDrawer>;
}

export function ExceptionDetails({ api, id, revision, refresh, canDecide, close, openAsset }: {
  api: Api; id: number; revision: number; refresh: () => void; canDecide: boolean;
  close: () => void; openAsset: (id: number) => void;
}) {
  const path = `${rulesPath}/exceptions/${id}`;
  const resource = useResource<OrderException>(api, path, revision, false, true);
  const data = resource.error ? undefined : resource.value;
  const operation = useMutation();
  return <WorkbenchDrawer title="本单特批详情" onDismiss={close}>
    {resource.error ? <Alert type="error" showIcon message={resource.error} /> : data ? <Card size="small">
      <Descriptions column={1} items={[
        { key: 'risk', label: riskNames[data.risk], children: data.object_id },
        { key: 'proposal', label: '提案编号', children: data.proposal_id },
        { key: 'state', label: '状态', children: <Tag>{statusNames[data.status]}</Tag> },
        { key: 'expires', label: '特批到期日（含当日）', children: data.expires_on },
        { key: 'reason', label: '理由', children: data.reason ?? '—' },
        { key: 'actor', label: '登记人', children: `账号 ${data.actor_id}` },
        { key: 'time', label: '登记时间', children: dateLabel(data.created_at) },
        ...(data.revoked_at ? [{ key: 'revoke', label: '撤销', children: `${dateLabel(data.revoked_at)} · 账号 ${data.revoked_by}` }] : []),
      ]} />
      {operation.result.error && <Alert type="error" showIcon message={operation.result.error} />}
      <Space wrap>
        {data.proposed_asset_id && canDecide && <Button onClick={() => openAsset(data.proposed_asset_id!)}>查看规则申请</Button>}
        {canDecide && data.status === 'active' && <Popconfirm title="撤销后将恢复通用规则约束，确认撤销？"
          okText="撤销特批" cancelText="取消" onConfirm={() => operation.run(async () => {
            try { await api(`${path}/revoke`, { method: 'POST', body: {} }); } finally { refresh(); }
          }, '已撤销特批')}><Button danger disabled={operation.pending}>撤销特批</Button></Popconfirm>}
      </Space>
    </Card> : <Spin aria-label="正在读取本单特批" />}
  </WorkbenchDrawer>;
}
