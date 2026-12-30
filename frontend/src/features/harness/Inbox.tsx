import { DrawerForm, ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, Card, Empty, Input, Pagination, Select, Space, Spin } from 'antd';
import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { workbenchDrawerWidth } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { errorMessage } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { scopedBusinessLink } from '../analytics/playbook/analysis-target';
import { inboxPath, inboxPermissions, riskLabels, statusLabels, type Activation, type AssetGate, type InboxItem,
  type InboxPageData, type Proposal } from './api';
import { StopCard } from './StopCard';

const kinds = {
  proposal: '业务提案', asset: '待激活草案', fde: 'FDE 治理草案',
  ruling: '指标口径裁决', supplement: '数据缺口补录', ocr: 'OCR 校准', followup: '岗位跟进',
};
const activationLabels: Record<Activation, string> = {
  activate: '激活启用', decline: '暂不启用', return: '退回微调',
};
const limit = 20;

function ActivationCard({ item, api, saved }: {
  item: AssetGate; api: Api; saved: (message: string) => void;
}) {
  type Target = { action: Activation; id: number; version: number; workspace: number };
  const [selection, choose] = useState<Target>();
  const [error, setError] = useState<string>();
  const [pending, setPending] = useState(false);
  const matches = (target: Target) => target.id === item.asset_id && target.version === item.version
    && target.workspace === item.workspace_id;
  const snapshot = (action: Activation): Target => ({ action, id: item.asset_id, version: item.version, workspace: item.workspace_id });
  const dialog = selection && matches(selection) ? selection : undefined;

  async function decide(target: Target, reason?: string) {
    if (pending || !matches(target)) return false;
    setPending(true);
    setError(undefined);
    try {
      await api(`/harness/assets/${target.id}/decisions`, { method: 'POST', body: {
        action: target.action, version: target.version, reason: reason?.trim() || undefined,
      } });
      saved(target.action === 'activate' ? '已激活启用' : '已提交草案处置');
      return true;
    } catch (error) {
      setError(errorMessage(error));
      return false;
    } finally {
      setPending(false);
    }
  }

  return <Card size="small" title={item.asset_kind === 'rule' ? '待激活规则' : '待激活指导书'}>
    <p><strong>{item.title}</strong></p>
    <p>{item.summary}</p>
    {error && !dialog && <Alert type="error" message={error} />}
    <Space wrap>
      <Button type="primary" loading={pending && !dialog} onClick={() => void decide(snapshot('activate'))}>激活启用</Button>
      <Button disabled={pending} onClick={() => choose(snapshot('decline'))}>暂不启用</Button>
      <Button disabled={pending} onClick={() => choose(snapshot('return'))}>退回微调</Button>
    </Space>
    {dialog && <DrawerForm<{ reason?: string }> title={activationLabels[dialog.action]} open width={workbenchDrawerWidth('form')}
      drawerProps={{ destroyOnHidden: true, maskClosable: !pending }}
      onOpenChange={(open) => { if (!open && !pending) choose(undefined); }}
      onFinish={(data) => decide(dialog, data.reason)}>
      {error && <Alert type="error" message={error} />}
      <ProFormTextArea name="reason" label="处理说明" fieldProps={{ maxLength: 500 }}
        rules={dialog.action === 'return' ? [{ required: true, whitespace: true }] : undefined} />
    </DrawerForm>}
  </Card>;
}

function InboxCard({ api, item, channel, saved, refresh }: {
  api: Api; item: InboxItem; channel: 'web' | 'assistant'; saved: (message: string) => void; refresh: () => void;
}) {
  if (item.kind === 'proposal') {
    return <StopCard key={`${item.workspace_id}:${item.version}:${item.fact_version}`}
      api={api} card={item} channel={channel} onReceipt={saved} onRefresh={refresh} />;
  }
  if (item.kind === 'asset' && 'asset_id' in item) {
    return <ActivationCard key={`${item.workspace_id}:${item.version}`} api={api} item={item} saved={saved} />;
  }
  if (item.kind === 'followup') {
    return <FollowupCard api={api} item={item} saved={saved} />;
  }
  return <Card size="small" title={kinds[item.kind]}><a href={item.url}>{item.title}</a></Card>;
}

function FollowupCard({ api, item, saved }: { api: Api; item: Exclude<InboxItem, { kind: 'proposal' }>;
  saved: (message: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const unassigned = item.status === 'unassigned';
  async function submit() {
    if (busy) return;
    setBusy(true);
    setError(undefined);
    try {
      await api(`/harness/followups/${item.id}/${unassigned ? 'reassign' : 'complete'}`, { method: 'POST' });
      saved(unassigned ? '已重新分派跟进岗位' : '跟进已完成');
    } catch (error) {
      setError(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }
  return <Card size="small" title="岗位跟进">
    {error && <Alert type="error" showIcon message={error} />}
    <Space wrap>
      <a href={item.url}>{item.title}</a>
      {(item.status === 'pending' || unassigned) && <Button loading={busy} onClick={() => void submit()}>
        {unassigned ? '重新分派' : '完成跟进'}
      </Button>}
    </Space>
  </Card>;
}

export function InboxItems({ api, path, channel, limit: pageSize, fixed = false }: {
  api: Api; path: string; channel: 'web' | 'assistant'; limit: number; fixed?: boolean;
}) {
  const [offset, changePage] = useState(0);
  const [revision, setRevision] = useState(0);
  const [receipt, setReceipt] = useState<string>();
  const selected = useResource<InboxPageData>(api,
    `${path}${path.includes('?') ? '&' : '?'}limit=${pageSize}&offset=${offset}`, revision, false, true);
  const refresh = () => setRevision((value) => value + 1);
  const saved = (message: string) => {
    setReceipt(message);
    refresh();
  };

  return <div className="harness-stack">
    {receipt && <Alert type="success" showIcon message={receipt} />}
    {selected.error && <Alert type="error" showIcon message={selected.error}
      action={<Button onClick={refresh}>重试</Button>} />}
    {selected.pending && !selected.error && <Spin aria-label="正在加载待办" />}
    {selected.value && !selected.error && <>
      {selected.value.items.length === 0 && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前没有符合条件的待办" />}
      {selected.value.items.map((item) => <InboxCard
        key={item.kind === 'proposal' ? `proposal-${item.proposal_id}` : `${item.kind}-${item.id}-${item.url}`}
        item={item} api={api} channel={channel} saved={saved} refresh={refresh} />)}
      {!fixed && (selected.value.total > pageSize || offset > 0) && <Pagination pageSize={pageSize}
        current={offset / pageSize + 1} total={selected.value.total} showSizeChanger={false}
        onChange={(page) => changePage((page - 1) * pageSize)} />}
    </>}
  </div>;
}

export function InboxPanel({ context }: { context: PageContext }) {
  if (!context.workspace || context.wrongWorkspace || !inboxPermissions.some(context.allows)) return null;
  return <section className="harness-stack" aria-label="待我拍板">
    <h2>待我拍板</h2>
    <InboxItems key={context.workspace.id} api={context.api} path={inboxPath} channel="web" limit={3} fixed />
    <a href={scopedBusinessLink('/business/inbox', new URLSearchParams(), context.workspace.id)}>查看全部待办</a>
  </section>;
}

export function InboxPage({ context }: { context: PageContext }) {
  const [search] = useSearchParams();
  const requested = search.getAll('workspace');
  if (!context.workspace || context.wrongWorkspace || requested.length > 1
    || requested.length === 1 && requested[0] !== String(context.workspace.id)) {
    return <Alert type="warning" showIcon message="请选择可访问的企业工作空间" />;
  }
  const proposal = search.getAll('proposal');
  if (proposal.length) {
    if (proposal.length !== 1 || !/^[1-9]\d{0,9}$/.test(proposal[0]) || !context.allows('harness:read')) {
      return <Alert type="warning" showIcon message="未找到可访问的提案" />;
    }
    return <LinkedProposal key={`${context.workspace.id}/${proposal[0]}`} api={context.api}
      workspace={context.workspace.id} id={proposal[0]} />;
  }
  return <InboxWorkspace key={context.workspace.id} context={context} kind={search.get('kind')} />;
}

function LinkedProposal({ api, workspace, id }: { api: Api; workspace: number; id: string }) {
  const [revision, setRevision] = useState(0);
  const [receipt, setReceipt] = useState<string>();
  const refresh = () => setRevision((current) => current + 1);
  const target = useResource<Proposal>(api, `/harness/proposals/${id}`, revision, false, true);
  const card = target.value;
  return <div className="harness-stack">
    <a href={scopedBusinessLink('/business/inbox', new URLSearchParams(), workspace)}>查看全部待办</a>
    {receipt && <Alert type="success" showIcon message={receipt} />}
    {target.pending && <Spin aria-label="正在读取提案" />}
    {target.error && <Alert type="error" showIcon message={target.error} action={<Button onClick={refresh}>重试</Button>} />}
    {!target.error && card && card.workspace_id === workspace && String(card.proposal_id) === id &&
      <StopCard key={`${card.version}/${card.fact_version}`} card={card} api={api} channel="web"
        onRefresh={refresh} onReceipt={(message) => { setReceipt(message); refresh(); }} />}
  </div>;
}

function InboxWorkspace({ context, kind }: { context: PageContext; kind: string | null }) {
  const [filters, setFilters] = useState<Record<string, string>>(() => (
    kind && Object.hasOwn(kinds, kind) ? { kind } : { kind: '' }
  ));
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();
  const [scanning, setScanning] = useState(false);
  const [reload, setReload] = useState(0);
  const change = (key: string, value?: string) => setFilters((previous) => ({ ...previous, [key]: value ?? '' }));
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value));
  if (query.get('kind') !== 'proposal') query.delete('risk');
  const path = `${inboxPath}?${query}`;

  async function scan() {
    setScanning(true);
    try {
      await context.api('/harness/scan', { method: 'POST' });
      setMessage({ ok: true, text: '已安排风险重查，处理完成后可刷新查看。' });
    } catch (error) {
      setMessage({ ok: false, text: errorMessage(error) });
    } finally {
      setScanning(false);
    }
  }

  return <div className="page-stack">
    <div className="page-heading"><h1>待我拍板</h1>
      <a href={`/history?workspace=${context.workspace?.id}&history.category=business&history.kind=harness_proposal`}>提案处置历史</a>
    </div>
    <div className="harness-filters">
      <label>搜索<Input.Search allowClear aria-label="搜索待办" onSearch={(value) => change('q', value.trim())} /></label>
      <label>类型<Select allowClear aria-label="待办类型" value={filters.kind || undefined}
        options={Object.entries(kinds).map(([value, label]) => ({ value, label }))}
        onChange={(value) => change('kind', value)} /></label>
      {filters.kind === 'proposal' && <label>风险实例<Select allowClear aria-label="风险实例"
        options={Object.entries(riskLabels).map(([value, label]) => ({ value, label }))}
        onChange={(value) => change('risk', value)} /></label>}
      <label>状态<Select allowClear aria-label="待办状态" options={Object.entries(statusLabels).map(([value, label]) => ({ value, label }))}
        onChange={(value) => change('status', value)} /></label>
      <label>开始日期<Input type="date" aria-label="开始日期" onChange={(event) => change('from',
        event.target.value ? new Date(`${event.target.value}T00:00:00`).toISOString() : '')} /></label>
      <label>结束日期<Input type="date" aria-label="结束日期" onChange={(event) => change('to',
        event.target.value ? new Date(`${event.target.value}T23:59:59.999`).toISOString() : '')} /></label>
      <Button onClick={() => setReload((value) => value + 1)}>刷新</Button>
      {context.allows('harness:decide') && <Button loading={scanning} onClick={() => void scan()}>重查业务风险</Button>}
    </div>
    {message && <Alert type={message.ok ? 'info' : 'error'} message={message.text} />}
    <InboxItems key={`${path}:${reload}`} api={context.api} path={path} channel="web" limit={limit} />
  </div>;
}
