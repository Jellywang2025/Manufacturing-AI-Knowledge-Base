import { Alert, Button, Card, Collapse, Select, Space, Tabs, Tag } from 'antd';
import { useState } from 'react';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { AssetDetails, ContentDetails, ExceptionDetails, draftStatuses } from './AssetDetails';
import { AssetEditor } from './AssetEditor';
import { AssetLedger } from './AssetLedger';
import {
  dateLabel, ledgerField, riskNames, rulesActivate, rulesPath, rulesRead, statusNames,
  type ActivationCard, type Asset, type AssetDetail, type IndustryRule, type Kind, type OrderException, type Risk,
} from './api';
import './rule-assets.css';

type Tab = 'rule' | 'guide' | 'pending' | 'exceptions';

const tabs: { key: Tab; label: string }[] = [
  { key: 'rule', label: '业务规则' },
  { key: 'guide', label: '场景指导书' },
  { key: 'pending', label: '待激活' },
  { key: 'exceptions', label: '本单特批' },
];

const identifier = (raw: string | null) => {
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 && id <= 2147483647 ? id : undefined;
};

export function RuleAssetsPage({ context }: { context: PageContext }) {
  if (context.wrongWorkspace || !context.workspace) return <Alert type="warning" showIcon message="请选择可访问的企业工作空间" />;
  if (!context.allows(rulesRead)) return <Alert type="warning" showIcon message="当前账号无权查看规则与指导书" />;
  return <AssetWorkbench key={`${context.workspace.id}:${context.profile.user_id}:${context.profile.data_scope}:${context.profile.permissions.join(',')}`}
    context={context} workspaceId={context.workspace.id} />;
}

function AssetWorkbench({ context, workspaceId }: { context: PageContext; workspaceId: number }) {
  const { api, profile } = context;
  const fde = profile.is_fde_admin;
  const canDecide = !fde && profile.data_scope === 'ALL' && context.allows(rulesActivate);
  const mayReadExceptions = fde || (profile.data_scope === 'ALL'
    && (context.allows('analytics:metric:receivables') || context.allows('otc:commitment:read')));
  const available = tabs.filter(({ key }) => key === 'pending' ? canDecide : key !== 'exceptions' || mayReadExceptions);
  const [params, , setParams] = useOptionalSearch();
  const tab = available.find(({ key }) => key === params.get('ruleTab'))?.key ?? 'rule';
  const asset = identifier(params.get('asset'));
  const exception = identifier(params.get('exception'));
  const [revision, setRevision] = useState(0);
  const [editing, setEditing] = useState<{ kind: Kind; asset?: AssetDetail }>();
  const riskField = ledgerField(workspaceId, 'exceptions', 'risk');
  const riskValue = params.get(riskField);
  const exceptionRisk = riskValue === 'receivable' || riskValue === 'commitment' ? riskValue : undefined;
  const defaults = useResource<IndustryRule[]>(api, tab === 'rule' ? `${rulesPath}/defaults` : null, revision, false, true);
  const refresh = () => setRevision((previous) => previous + 1);
  const open = (key?: 'asset' | 'exception', id?: number) => {
    const next = new URLSearchParams(params);
    next.delete('asset');
    next.delete('exception');
    if (key && id !== undefined) next.set(key, String(id));
    setParams(next);
  };
  const setExceptionRisk = (risk: Risk | undefined) => {
    const next = new URLSearchParams(params);
    if (risk) next.set(riskField, risk); else next.delete(riskField);
    next.delete(ledgerField(workspaceId, 'exceptions', 'page'));
    setParams(next);
  };

  return <div className="page-stack rule-assets">
    <div className="page-heading"><h1>规则与场景指导书</h1></div>
    <Tabs activeKey={tab} items={available} onChange={(key) => {
      const next = new URLSearchParams(params);
      next.set('ruleTab', key);
      next.delete('asset');
      next.delete('exception');
      setParams(next);
    }} />
    {tab === 'rule' && defaults.value && !defaults.error && <Collapse ghost items={[{
      key: 'defaults', label: '行业默认规则', children: <div className="rule-defaults">
        {defaults.value.map((rule) => <Card key={rule.object_type} size="small" title={rule.title}>
          <p>{rule.summary}</p><ContentDetails content={rule.content} />
        </Card>)}
      </div>,
    }]} />}
    {(tab === 'rule' || tab === 'guide') && <AssetLedger<Asset>
      key={tab} api={api} name={`assets-${tab}`} path={`${rulesPath}?kind=${tab}`} revision={revision} refresh={refresh}
      workspaceId={workspaceId}
      statuses={fde || canDecide ? draftStatuses : ['active']}
      toolbar={fde ? [<Button key="add" type="primary" onClick={() => setEditing({ kind: tab })}>
        {tab === 'rule' ? '新建规则' : '新建指导书'}
      </Button>] : []}
      columns={[
        { title: '名称', render: (_, row) => <Button type="link" onClick={() => open('asset', row.id)}>{row.title}</Button> },
        { title: '目标对象', render: (_, row) => riskNames[row.object_type] },
        { title: '状态', render: (_, row) => <Tag>{statusNames[row.status]}</Tag> },
        { title: '当前版本', dataIndex: 'version' },
        { title: '更新时间', render: (_, row) => dateLabel(row.updated_at) },
      ]} />}
    {tab === 'pending' && <AssetLedger<ActivationCard> api={api} name="rules-pending" path={`${rulesPath}/pending`}
      rowKey={(row) => row.asset_id} revision={revision} refresh={refresh} workspaceId={workspaceId}
      columns={[
        { title: '待我决定', render: (_, row) => <div className="rule-activation-card">
          <strong>{row.title}</strong><p>{row.summary}</p>
          <Space wrap>
            <Tag>{row.kind === 'rule' ? '规则' : '指导书'}</Tag>
            <span>{riskNames[row.object_type]} · 版本 {row.version}</span>
            <Button type="primary" onClick={() => open('asset', row.asset_id)}>查看并决定</Button>
          </Space>
        </div> },
        { title: '提交时间', render: (_, row) => dateLabel(row.created_at) },
      ]} />}
    {tab === 'exceptions' && <AssetLedger<OrderException> api={api} name="exceptions" workspaceId={workspaceId} filterActor
      path={`${rulesPath}/exceptions${exceptionRisk ? '?risk=' + exceptionRisk : ''}`} revision={revision} refresh={refresh}
      statuses={['active', 'expired', 'revoked']}
      toolbar={[<Select key="risk" aria-label="筛选特批对象" placeholder="全部对象" allowClear value={exceptionRisk}
        options={Object.entries(riskNames).map(([value, label]) => ({ value, label }))}
        onChange={setExceptionRisk} />]}
      columns={[
        { title: '原单', render: (_, row) => <Button type="link" onClick={() => open('exception', row.id)}>{row.object_id}</Button> },
        { title: '对象', render: (_, row) => riskNames[row.risk] },
        { title: '有效至', dataIndex: 'expires_on' },
        { title: '状态', render: (_, row) => <Tag>{statusNames[row.status]}</Tag> },
        { title: '登记时间', render: (_, row) => dateLabel(row.created_at) },
      ]} />}
    {asset !== undefined && !editing && <AssetDetails key={asset} api={api} id={asset} revision={revision} workspaceId={workspaceId}
      refresh={refresh} fde={fde} canDecide={canDecide} close={() => open()}
      edit={(record) => setEditing({ kind: record.kind, asset: record })} />}
    {exception !== undefined && mayReadExceptions && <ExceptionDetails key={exception} api={api} id={exception}
      revision={revision} refresh={refresh} canDecide={canDecide} close={() => open()}
      openAsset={(id) => open('asset', id)} />}
    {editing && fde && <AssetEditor api={api} kind={editing.kind} existing={editing.asset}
      close={() => setEditing(undefined)} saved={(id) => {
        setEditing(undefined);
        refresh();
        open('asset', id);
      }} />}
  </div>;
}
