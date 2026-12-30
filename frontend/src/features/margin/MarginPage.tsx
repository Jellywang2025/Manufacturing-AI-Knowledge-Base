import { Alert, Button, Card, Col, Descriptions, Input, Row as GridRow, Select, Space, Spin, Statistic, Switch, Tabs, Tag } from 'antd';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useResource } from '../../lib/use-resource';
import type { PageContext } from '../../routes/page';
import { scopedBusinessLink } from '../analytics/playbook/analysis-target';
import { StopCard } from '../harness/StopCard';
import type { Proposal } from '../harness/api';
import { amount, basisNames, marginPath, orderPath, rate, type Basis, type Policy, type Result, type Row } from './api';
import { CostEditor, PolicyEditor } from './MarginEditor';
import { MarginHistory } from './MarginHistory';

const options = Object.entries(basisNames).map(([value, label]) => ({ value, label }));
const statuses = [{ value: 'valid', label: '依据齐备' }, { value: 'missing_basis', label: '成本缺失·待补依据' }];
const basisComponents = { revenue: '收入', cost: '生产成本', expedite: '加急费', freight: '运费', discount: '折让' } as const;
const fieldLabels: Record<string, string> = { ...basisComponents, sales_order_no: '销售订单', contract_no: '合同',
  order_amount: '签约金额', invoice_amount: '开票金额', payment_amount: '实收金额', red_aligned: '红字核对' };

export function MarginPage({ context }: { context: PageContext }) {
  const { profile, workspace } = context;
  if (!workspace || context.wrongWorkspace) return <Alert type="warning" message="请选择可访问的企业工作空间" showIcon />;
  if (profile.is_fde_admin || !context.allows('margin:read')) return <Alert type="warning" message="当前账号无权查看订单毛利" showIcon />;
  return <MarginWorkbench key={workspace.id + ':' + profile.user_id + ':' + profile.permissions.join(',')}
    context={context} workspaceId={workspace.id} />;
}

function MarginWorkbench({ context, workspaceId }: { context: PageContext; workspaceId: number }) {
  const { api } = context;
  const [search, , write] = useOptionalSearch();
  const [revision, setRevision] = useState(0);
  const [editing, edit] = useState<'policy' | 'cost'>();
  const [feedback, setFeedback] = useState('');
  const read = (key: string) => search.get('margin.' + key) ?? '';
  const set = (updates: Record<string, string | undefined>) => {
    const next = new URLSearchParams(search);
    Object.entries(updates).forEach(([key, value]) => value ? next.set('margin.' + key, value) : next.delete('margin.' + key));
    write(next);
  };
  const refresh = () => setRevision((current) => current + 1);
  const saved = (message: string) => { setFeedback(message); refresh(); };
  const policy = useResource<Policy>(api, marginPath + '/policy', revision, false, true);
  const history = read('tab') === 'history';
  const selected = read('detail') || search.get('order_no') || '';
  const page = Math.min(100000, Math.max(1, Number(read('page')) || 1));
  const size = [10, 20, 50, 100].includes(Number(read('size'))) ? Number(read('size')) : 20;
  const basis = (options.some((option) => option.value === read('basis')) ? read('basis') : undefined) as Basis | undefined;
  const include = read('expedite') ? read('expedite') === 'true' : undefined;
  const params = new URLSearchParams({ limit: String(size), offset: String((page - 1) * size) });
  for (const field of ['q', 'region', 'status', 'metric'] as const) if (read(field)) params.set(field, read(field));
  if (/^\d{4}-\d{2}$/u.test(read('period'))) params.set('period', read('period') + '-01');
  const baseline = useResource<Result>(api, history ? null : marginPath + '/orders?' + params, revision, false, true);
  if (basis) params.set('basis', basis);
  if (include !== undefined) params.set('include_expedite', String(include));
  const comparing = basis !== undefined || include !== undefined;
  const comparison = useResource<Result>(api, history || !comparing ? null : marginPath + '/orders?' + params, revision, false, true);
  const list = comparing ? comparison : baseline;
  const historical = params.get('period');
  const detail = useResource<Row>(api, history || !selected || historical ? null : orderPath(selected), revision, false, true);
  const snapshot = useResource<Result>(api, history || !selected || !historical ? null
    : marginPath + '/orders?' + new URLSearchParams({ period: historical, order_no: selected, limit: '1' }),
  revision, false, true);
  const detailValue = historical ? snapshot.value?.items[0] : detail.value;
  const detailError = historical ? snapshot.error : detail.error;
  const proposal = useResource<Proposal>(api, detailValue?.proposal_id && context.allows('margin:decide')
    ? '/harness/proposals/' + detailValue.proposal_id : null, revision, false, true);
  const canEditPolicy = context.profile.data_scope === 'ALL' && context.allows('margin:decide');
  const historyId = Number(read('change'));
  const chooseOrder = (number?: string) => {
    const next = new URLSearchParams(search);
    next.delete('order_no');
    if (number) next.set('margin.detail', number); else next.delete('margin.detail');
    write(next);
  };

  return <div className="page-stack">
    <div className="page-heading"><h1>订单毛利与异常损耗</h1></div>
    {feedback && <Alert type="success" message={feedback} closable onClose={() => setFeedback('')} />}
    <Tabs activeKey={history ? 'history' : 'orders'} onChange={(key) => set({ tab: key, detail: undefined, change: undefined })}
      items={[{ key: 'orders', label: '订单毛利' }, { key: 'history', label: '变更历史' }]} />
    {history ? <MarginHistory api={api} workspaceId={workspaceId} revision={revision} refresh={refresh}
      selected={historyId > 0 ? historyId : undefined} open={(id) => set({ change: id?.toString() })} /> : <>
      {policy.error && <Alert type="error" showIcon message={policy.error} />}
      <GridRow gutter={[12, 12]}>
        <Col xs={24} sm={8}><Card size="small"><Statistic title="不含税毛利（元）" value={amount(list.value?.margin)} /></Card></Col>
        <Col xs={24} sm={8}><Card size="small"><Statistic title="毛利率" value={rate(list.value?.margin_rate)} /></Card></Col>
        <Col xs={24} sm={8}><Card size="small">
          <Statistic title="成本缺失·待补依据（单）" value={list.value?.missing_count ?? '—'} />
          <span>待补订单收入 {amount(list.value?.breakdown.find(({ code }) => code === 'pending_revenue')?.value)} 元</span>
        </Card></Col>
      </GridRow>
      {policy.value && <Card size="small" title="收入与加急费口径" extra={canEditPolicy
        && <Button onClick={() => edit('policy')}>确认企业口径</Button>}>
        <Space wrap>
          <span>企业生效口径 {basisNames[policy.value.basis]} · {policy.value.include_expedite ? '分摊加急费' : '不分摊加急费'} · 红线 {rate(policy.value.redline)}</span>
          <Select aria-label="对照收入" placeholder="选择对照收入" allowClear value={basis} options={options}
            onChange={(value) => set({ basis: value, page: undefined })} style={{ minWidth: 150 }} />
          <label>对照分摊加急费{' '}<Switch checked={include ?? policy.value.include_expedite}
            onChange={(value) => set({ expedite: String(value), page: undefined })} /></label>
          {comparing && <Button onClick={() => set({ basis: undefined, expedite: undefined, page: undefined })}>清除对照</Button>}
        </Space>
        {comparing && baseline.value && comparison.value && <Descriptions size="small" column={{ xs: 1, sm: 2 }} items={[
          { key: 'official', label: '企业口径毛利', children: amount(baseline.value.margin) + ' 元 · ' + rate(baseline.value.margin_rate) },
          { key: 'compared', label: '对照口径毛利', children: amount(comparison.value.margin) + ' 元 · ' + rate(comparison.value.margin_rate) },
        ]} />}
      </Card>}
      <Space wrap>
        <Input aria-label="区域" placeholder="输入区域，例如华东" allowClear value={read('region')} maxLength={120}
          onChange={(event) => set({ region: event.target.value, page: undefined })} />
        <Input type="month" aria-label="归属月份" value={read('period')}
          onChange={(event) => set({ period: event.target.value, page: undefined })} />
        <Select aria-label="筛选依据状态" placeholder="全部状态" allowClear value={read('status') || undefined}
          options={statuses} onChange={(value) => set({ status: value, page: undefined })} style={{ minWidth: 170 }} />
        <Select aria-label="毛利指标" value={read('metric') || 'margin'}
          options={[{ value: 'margin', label: '金额排名' }, { value: 'margin_rate', label: '毛利率排名' },
            { value: 'margin_change', label: '与上月对照' }]}
          onChange={(value) => set({ metric: value, page: undefined })} />
      </Space>
      {list.error && <Alert type="error" showIcon message={list.error} />}
      {read('metric') === 'margin_change' && list.value && <Descriptions size="small" title="与上期对照"
        items={list.value.breakdown.filter((item) => item.code.endsWith('_change')).map((item) => ({
          key: item.code, label: item.label,
          children: item.code === 'margin_rate_change' ? rate(item.value) : amount(item.value),
        }))} />}
      <BusinessTable<Row> id="order-margin" rowKey="order_no" rows={list.error ? [] : list.value?.items ?? []}
        onRefresh={refresh} loading={list.pending} compact columns={[
          { title: '销售订单', render: (_, item) => <Button type="link" onClick={() => chooseOrder(item.order_no)}>{item.order_no}</Button> },
          { title: '不含税收入（元）', render: (_, item) => amount(item.revenue) },
          { title: '毛利（元）', render: (_, item) => amount(item.margin) },
          { title: '毛利率', render: (_, item) => rate(item.margin_rate) },
          { title: '状态', render: (_, item) => item.status === 'missing_basis' ? <Tag color="gold">成本缺失·待补依据</Tag>
            : item.proposal_id ? <Tag color="volcano">低毛利待复核</Tag> : <Tag>依据齐备</Tag> },
        ]} remote={{ total: list.value?.total ?? 0, page, size, keyword: read('q'),
          onKeyword: (value) => set({ q: value, page: undefined }),
          onPage: (next, limit) => set({ page: String(next), size: String(limit) }),
        }} />
    </>}
    {!history && selected && editing !== 'cost' && <WorkbenchDrawer title={'毛利依据 · ' + selected} onDismiss={() => chooseOrder()}>
      {detailError ? <Alert type="error" showIcon message={detailError} /> : detailValue ? <>
        <Space wrap>
          <Tag>{basisNames[detailValue.basis]}</Tag>
          <Tag>{detailValue.include_expedite ? '分摊加急费' : '不分摊加急费'}</Tag>
          <Link to={scopedBusinessLink('/analysis/overview', new URLSearchParams({ sales_order_no: selected }), workspaceId)}>查看经营原单</Link>
          {!historical && context.allows('margin:write') && <Button type="primary" onClick={() => edit('cost')}>补录成本</Button>}
        </Space>
        {detailValue.reasons.length > 0 && <Alert type="warning" showIcon message={detailValue.reasons.join('、')} />}
        <Descriptions size="small" column={2} items={Object.entries(basisComponents).map(([key, label]) => ({
          key, label, children: amount(detailValue[key as keyof typeof basisComponents]) + ' 元',
        }))} />
        <h3>依据</h3>
        <ul>{detailValue.evidence.map((item, index) => <li key={item.record_id + item.field + index}>
          {fieldLabels[item.field] ?? item.field} · {item.record_id}{item.batch ? ' · 批次 ' + item.batch : ''}
          {item.reference && <div>{item.reference}</div>}
        </li>)}</ul>
        {detailValue.proposal_id && context.allows('margin:decide') && <Space direction="vertical" style={{ width: '100%' }}>
          <Link to={scopedBusinessLink('/business/inbox', new URLSearchParams({ kind: 'proposal' }), workspaceId)}>查看待我拍板</Link>
          {proposal.error && <Alert type="error" message={proposal.error} />}
          {proposal.value && <StopCard key={proposal.value.version} card={proposal.value} api={api} channel="web"
            onReceipt={saved} onRefresh={refresh} />}
        </Space>}
      </> : historical && snapshot.value ? <Alert type="info" message="该月无此订单的毛利依据" /> : <Spin />}
    </WorkbenchDrawer>}
    {!history && editing === 'cost' && detail.value && context.allows('margin:write') && <CostEditor api={api}
      row={detail.value} close={() => { edit(undefined); refresh(); }} saved={() => saved('毛利依据已保存')} />}
    {!history && editing === 'policy' && policy.value && canEditPolicy && <PolicyEditor api={api}
      policy={policy.value} close={() => { edit(undefined); refresh(); }} saved={() => saved('企业毛利口径已确认')} />}
  </div>;
}
