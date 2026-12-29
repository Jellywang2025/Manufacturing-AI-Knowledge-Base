import { Alert, App, Button, Card, Descriptions, Form, Input, Popconfirm, Space, Spin, Tabs, Tag } from 'antd';
import { lazy, Suspense, useState } from 'react';
import { WorkbenchDrawer, GuardedDrawerForm } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { AssetLedger } from './AssetLedger';
import {
  actionNames, dateLabel, metricNames, operatorNames, phaseNames, riskNames, rulesPath, statusNames,
  type Activation, type AssetDetail, type AssetEvent, type AssetVersion, type Content, type OrderException,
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

function VersionHistory({ api, path, revision, refresh }: {
  api: Api; path: string; revision: number; refresh: () => void;
}) {
  const [chosen, choose] = useState<number[]>([]);
  const [compare, showCompare] = useState(false);
  const [view, viewVersion] = useState<number>();
  const detail = useResource<AssetVersion>(api, view ? `${path}/versions/${view}` : null, revision, false, true);
  const ordered = [...chosen].sort((left, right) => left - right);
  return <>
    <AssetLedger<AssetVersion> api={api} name="rule-versions" path={`${path}/versions`} revision={revision} refresh={refresh}
      toolbar={[<Button key="compare" disabled={chosen.length !== 2} onClick={() => showCompare(true)}>对比所选版本</Button>]}
      selection={{
        selectedRowKeys: chosen, preserveSelectedRowKeys: true,
        onChange: (ids) => choose(ids.map(Number).slice(-2)),
      }}
      columns={[
        { title: '版本', render: (_, row) => <Button type="link" onClick={() => viewVersion(row.version)}>版本 {row.version}</Button> },
        { title: '名称', dataIndex: 'title' },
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

function EventHistory({ api, path, revision, refresh }: {
  api: Api; path: string; revision: number; refresh: () => void;
}) {
  return <AssetLedger<AssetEvent> api={api} name="rule-events" path={`${path}/events`} revision={revision} refresh={refresh}
    statuses={draftStatuses} columns={[
      { title: '操作', dataIndex: 'action', renderText: (value: string) => actionNames[value] ?? value },
      { title: '版本', dataIndex: 'version' },
      { title: '意见', dataIndex: 'reason', ellipsis: true },
      { title: '操作人', render: (_, row) => `账号 ${row.actor_id}` },
      { title: '时间', renderText: (value: string) => dateLabel(value), dataIndex: 'created_at' },
    ]} />;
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

export function AssetDetails({ api, id, revision, refresh, fde, canDecide, edit, close }: {
  api: Api; id: number; revision: number; refresh: () => void; fde: boolean; canDecide: boolean;
  edit: (asset: AssetDetail) => void; close: () => void;
}) {
  const path = `${rulesPath}/${id}`;
  const asset = useResource<AssetDetail>(api, path, revision, false, true);
  const data = asset.error ? undefined : asset.value;
  const operation = useMutation();
  const { message } = App.useApp();
  const [alternate, pickAlternate] = useState<'return' | 'decline'>();
  const canEdit = fde && data?.source === 'factory' && data.status !== 'pending';
  const mayDisable = data?.source === 'factory' && data.status !== 'disabled'
    && ((fde && data.active_version === null) || canDecide);
  const pending = data?.status === 'pending' && canDecide;
  async function change(action: Activation | 'submit' | 'disable', reason?: string) {
    if (data === undefined) return;
    const decision = action !== 'submit' && action !== 'disable';
    try {
      await api(`${path}/${decision ? 'decisions' : action}`, {
        method: 'POST', body: decision ? { version: data.version, action, reason } : { version: data.version },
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
          onClick={() => void operation.run(() => change('submit'), '已提交待激活')}>提交待激活</Button>}
        {pending && <>
          <Button type="primary" disabled={operation.pending}
            onClick={() => void operation.run(() => change('activate'), '已启用')}>激活启用</Button>
          <Button disabled={operation.pending} onClick={() => pickAlternate('decline')}>暂不启用</Button>
          <Button disabled={operation.pending} onClick={() => pickAlternate('return')}>退回微调</Button>
        </>}
        {mayDisable && <Popconfirm title="确认停用此资产？" okText="停用" cancelText="取消"
          onConfirm={() => operation.run(() => change('disable'), '已停用')}>
          <Button danger disabled={operation.pending}>停用</Button>
        </Popconfirm>}
      </Space>
      <Tabs items={[
        { key: 'content', label: '内容', children: <ContentDetails content={data.content} /> },
        { key: 'versions', label: '版本历史', children: <VersionHistory api={api} path={path} revision={revision} refresh={refresh} /> },
        { key: 'events', label: '操作历史', children: <EventHistory api={api} path={path} revision={revision} refresh={refresh} /> },
      ]} />
      {alternate && <ReturnForm action={alternate} apply={(reason) => change(alternate, reason)}
        close={() => pickAlternate(undefined)} />}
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
