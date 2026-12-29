import { ProForm, ProFormSelect, ProFormSwitch, ProFormText } from '@ant-design/pro-components';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, App, Button, Card, Descriptions, Drawer, Empty, Select, Space, Tabs, Tag } from 'antd';
import { useState } from 'react';
import { useInRouterContext, useSearchParams } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { GuardedDrawerForm, workbenchDrawerWidth } from '../../../components/WorkbenchDrawer';
import { errorMessage, type Api } from '../../../lib/api';
import type { Profile } from '../../system/types';
import { RulingPage } from '../rulings/RulingPage';
import { canChangeRulings, canReadRulings, confirmPermission } from '../rulings/types';
import { MetricCardEditor, MetricSpecEditor } from './MetricEditors';
import { MetricSeries } from './MetricSeries';
import { MetricVersionDiff } from './MetricVersionDiff';
import type { MetricCard, MetricSeries as Series, MetricSnapshot, MetricSpec, MetricVersion } from './metricTypes';
import { useOntologyList } from './resources';
import './open.css';

const path = '/ontology/metrics';
const labels = { pending: '待签字', confirmed: '已签字', inactive: '已停用' };

function recentPeriod() {
  const end = new Date();
  const start = new Date(end);
  start.setDate(start.getDate() - 90);
  const format = (date: Date) => date.toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' });
  return { start_on: format(start), end_on: format(end) };
}

type PageProps = { api: Api; profile: Profile; hasWorkspace: boolean };
type Target = { tab: 'metrics' | 'legacy'; id: number; workspace?: number };

function routeId(value: string | undefined) {
  return value && /^[1-9]\d{0,9}$/.test(value) && Number(value) <= 2_147_483_647 ? Number(value) : undefined;
}

function readTarget(search: URLSearchParams, profile: Profile): Target | 'invalid' | undefined {
  const metric = search.getAll('metric');
  const ruling = search.getAll('ruling');
  if (!metric.length && !ruling.length) return;
  const workspace = search.getAll('workspace');
  const workspaceId = routeId(workspace[0]);
  const id = routeId(metric[0] ?? ruling[0]);
  if (!id || metric.length + ruling.length !== 1 || workspace.length !== 1
    || !workspaceId || !profile.is_fde_admin && profile.workspace_id !== workspaceId) return 'invalid';
  return { tab: metric.length ? 'metrics' : 'legacy', id, workspace: workspaceId };
}

export function MetricsPage(props: PageProps) {
  return useInRouterContext() ? <RoutedMetrics {...props} /> : <MetricsTabs {...props} />;
}

function RoutedMetrics(props: PageProps) {
  const [search, setSearch] = useSearchParams();
  const target = readTarget(search, props.profile);
  function clearTarget() {
    const next = new URLSearchParams(search);
    next.delete('metric');
    next.delete('ruling');
    setSearch(next, { replace: true });
  }
  return <MetricsTabs {...props} target={target} clearTarget={clearTarget} />;
}

function MetricsTabs({ api, profile, hasWorkspace, target, clearTarget }: PageProps & {
  target?: Target | 'invalid'; clearTarget?: () => void;
}) {
  const [localTab, setLocalTab] = useState<string>();
  const active = target && target !== 'invalid' ? target : undefined;
  const permitted = canReadRulings(profile) && canChangeRulings(profile, confirmPermission);
  function dismissTarget() {
    setLocalTab(active?.tab);
    clearTarget?.();
  }
  if (!hasWorkspace) return <Empty description="请先选择工作空间" />;
  return <>
    {target === 'invalid' && <Alert type="error" showIcon message="裁决链接无效或不属于当前工作空间" />}
    {active && !permitted && <Alert type="warning" showIcon message="当前账号无法办理此裁决待办" />}
    {(!active || canReadRulings(profile)) && <Tabs activeKey={active?.tab ?? localTab ?? 'metrics'} onChange={(key) => {
      setLocalTab(key);
      if (active) clearTarget?.();
    }} items={[
      { key: 'metrics', label: '多指标裁决', children: <Metrics api={api} profile={profile}
        target={permitted && active?.tab === 'metrics' ? active : undefined} clearTarget={dismissTarget} /> },
      { key: 'legacy', label: '既有交付裁决', children: <RulingPage api={api} profile={profile} hasWorkspace
        targetId={permitted && active?.tab === 'legacy' ? active.id : undefined} clearTarget={dismissTarget} /> },
    ]} />}
  </>;
}

function useSave(api: Api) {
  const { message } = App.useApp();
  const cache = useQueryClient();
  return async (url: string, body: object, method = 'POST') => {
    try {
      await api(url, { method, body });
      await cache.invalidateQueries({ queryKey: ['open-ontology'] });
      void message.success('已保存');
      return true;
    } catch (error) {
      void message.error(errorMessage(error));
      return false;
    }
  };
}

function Metrics({ api, profile, target, clearTarget }: {
  api: Api; profile: Profile; target?: Target; clearTarget?: () => void;
}) {
  const [status, setStatus] = useState('');
  const [selected, setSelected] = useState<number>();
  const [adding, setAdding] = useState(false);
  const [definition, setDefinition] = useState<MetricSpec | 'new'>();
  const [editSpec, setEditSpec] = useState<number>();
  const canCreate = profile.is_fde_admin || profile.permissions.includes('ontology:ruling:create');
  const cards = useOntologyList<MetricCard>(api, path, true, status ? { status } : {});
  const specs = useQuery({ queryKey: ['open-ontology', 'metric-specs'],
    queryFn: ({ signal }) => api<MetricSpec[]>(`${path}/specs`, { signal }),
  });
  const save = useSave(api);
  const rows = cards.query.data?.rows ?? [];
  const shown = target?.id ?? selected;
  return <Space direction="vertical" size="large" style={{ width: '100%' }}>
    {cards.query.isError && <Alert type="error" message={errorMessage(cards.query.error)} />}
    <TrendQuery api={api} />
    <BusinessTable id="metricCards" rows={rows} rowKey="id" remote={cards.remote} loading={cards.query.isPending}
      onRefresh={async () => { await cards.query.refetch(); }} toolbar={[
        <Select key="status" aria-label="裁决状态" value={status} onChange={(value) => { setStatus(value); cards.resetPage(); }}
          options={[{ value: '', label: '全部状态' }, ...Object.entries(labels).map(([value, label]) => ({ value, label }))]} />,
        canCreate && <Button key="create" type="primary" onClick={() => setAdding(true)}>新建裁决卡</Button>,
        profile.is_fde_admin && <Button key="spec" onClick={() => setEditSpec(0)}>指标声明</Button>,
      ]} columns={[
        { title: '裁决卡', dataIndex: 'name', render: (_, row) => <Button type="link" onClick={() => {
          if (target) clearTarget?.();
          setSelected(row.id);
        }}>{row.name}</Button> },
        { title: '指标', render: (_, row) => `${row.spec.label}（${row.spec.unit}）` },
        { title: '状态', render: (_, row) => <Tag color={row.status === 'confirmed' ? 'green' : undefined}>{labels[row.status]}</Tag> },
        { title: '生效口径', render: (_, row) => row.effective?.definition ?? '—' },
        { title: '最近修订', render: (_, row) => row.latest ? `版本 ${row.latest.version} · ${row.latest.effective_on}` : '—' },
      ]} />
    {shown !== undefined && <MetricDetails key={`${target?.workspace ?? 'current'}:${shown}:${!!target}`}
      api={api} id={shown} profile={profile} canCreate={canCreate} target={target} close={() => {
        if (target) clearTarget?.();
        setSelected(undefined);
      }} />}
    {adding && <MetricCardEditor api={api} specs={specs.data ?? []} onClose={() => setAdding(false)}
      onSave={(body) => save(path, body)} />}
    {editSpec !== undefined && <Drawer title="指标声明" open width={workbenchDrawerWidth('detail')} onClose={() => setEditSpec(undefined)}>
      {specs.isError && <Alert type="error" message={errorMessage(specs.error)} />}
      <BusinessTable id="metricSpecs" rows={specs.data ?? []} rowKey="code" loading={specs.isPending}
        toolbar={[<Button key="add" type="primary" onClick={() => setDefinition('new')}>登记指标</Button>]} columns={[
          { title: '指标', dataIndex: 'label' }, { title: '单位', dataIndex: 'unit' }, { title: '版本', dataIndex: 'version' },
          { title: '操作', render: (_, row) => <Button type="link" onClick={() => setDefinition(row)}>修订声明</Button> },
        ]} />
    </Drawer>}
    {definition && <MetricSpecEditor api={api} draft={definition === 'new' ? undefined : definition} onClose={() => setDefinition(undefined)}
      onSave={(body) => save(`${path}/specs`, body)} />}
  </Space>;
}

type SeriesOption = { id: number; name: string; unit: string };

function TrendQuery({ api }: { api: Api }) {
  const request = useMutation({ mutationFn: (form: object) => api<Series[]>(`${path}/series`, { method: 'POST', body: form }) });
  const choices = useOntologyList<SeriesOption>(api, `${path}/series-options`, true);
  const [selected, setSelected] = useState<Record<number, SeriesOption>>({});
  const rows = choices.query.data?.rows ?? [];
  const options = new Map([...Object.values(selected), ...rows].map((row) => [row.id, row]));
  const { remote } = choices;
  return <Card title="指标趋势对照" size="small">
    {choices.query.error && <Alert type="error" message={errorMessage(choices.query.error)} />}
    <ProForm layout="inline" initialValues={recentPeriod()} submitter={{ resetButtonProps: false, searchConfig: { submitText: '查询趋势' } }}
      onFinish={async (form) => { await request.mutateAsync(form).catch(() => undefined); }}>
      <ProFormSelect name="card_ids" label="已签字裁决卡" mode="multiple" width="lg" rules={[{ required: true, type: 'array', max: 2 }]}
        options={[...options.values()].map((row) => ({ value: row.id, label: `${row.name}（${row.unit}）` }))}
        fieldProps={{
          showSearch: true, filterOption: false, autoClearSearchValue: false, maxCount: 2, loading: choices.query.isFetching,
          onSearch: remote.onKeyword,
          onSelect: (id: number) => {
            const row = options.get(id);
            if (row) setSelected((current) => ({ ...current, [id]: row }));
          },
          onDeselect: (id: number) => setSelected((current) => Object.fromEntries(
            Object.entries(current).filter(([key]) => Number(key) !== id),
          )),
          popupRender: (menu) => <>{menu}{remote.total > remote.size &&
            <Space onMouseDown={(event) => event.preventDefault()}>
              <Button disabled={remote.page === 1} onClick={() => remote.onPage(remote.page - 1, remote.size)}>上一页</Button>
              <Button disabled={remote.page * remote.size >= remote.total}
                onClick={() => remote.onPage(remote.page + 1, remote.size)}>下一页</Button>
            </Space>}
          </>,
        }} />
      <ProFormText name="start_on" label="开始日期" rules={[{ required: true }]} fieldProps={{ type: 'date' }} />
      <ProFormText name="end_on" label="结束日期" rules={[{ required: true }]} fieldProps={{ type: 'date' }} />
    </ProForm>
    {request.error && <Alert type="error" message={errorMessage(request.error)} />}
    {request.data && <MetricSeries series={request.data} />}
  </Card>;
}

function MetricDetails({ api, id, profile, canCreate, target, close }: {
  api: Api; id: number; profile: Profile; canCreate: boolean; target?: Target; close: () => void;
}) {
  const detail = `${path}/${id}`;
  const query = useQuery({
    queryKey: ['open-ontology', detail, target?.workspace, profile.user_id, profile.permissions, profile.role_ids],
    queryFn: ({ signal }) => api<MetricCard>(detail, { signal }),
    refetchOnMount: target ? 'always' : true,
    refetchOnWindowFocus: target ? 'always' : true,
  });
  const [edit, setEdit] = useState(false);
  const [sign, setSign] = useState(false);
  const [recalculate, setRecalculate] = useState(false);
  const [selectedVersion, setSelectedVersion] = useState<MetricVersion>();
  const [selectedSnapshot, setSelectedSnapshot] = useState<MetricSnapshot>();
  const [section, setSection] = useState('versions');
  const loaded = query.isSuccess && (!target || !query.isFetching) ? query.data : undefined;
  const staleTarget = target && loaded && (
    loaded.id !== id || !loaded.active || loaded.status !== 'pending' || loaded.owner_user_id !== profile.user_id
  );
  const card = staleTarget ? undefined : loaded;
  const history = useOntologyList<MetricVersion>(api, `${detail}/versions`, !!card && (section === 'versions' || recalculate));
  const snapshots = useOntologyList<MetricSnapshot>(api, `${detail}/snapshots`, !!card && section === 'snapshots');
  const trial = useMutation({ mutationFn: (form: Record<string, string>) => api<Series>(`${detail}/preview?${new URLSearchParams(form)}`) });
  const save = useSave(api);
  return <Drawer title={card?.name ?? '裁决卡详情'} open width={workbenchDrawerWidth('detail')} onClose={close}>
    {query.isError && <Alert type="error" message={errorMessage(query.error)} />}
    {staleTarget && <Alert type="warning" showIcon message="此裁决待办已失效" />}
    {card && <>
      <Descriptions column={2} size="small" items={[
        { key: 'metric', label: '指标', children: `${card.spec.label}（${card.spec.unit}）` },
        { key: 'status', label: '状态', children: labels[card.status] },
        { key: 'current', label: '生效口径', children: card.effective?.definition ?? '—' },
        { key: 'declared', label: '指标声明版本', children: card.spec.version },
      ]} />
      <Space wrap>
        {canCreate && <Button onClick={() => setEdit(true)}>编辑裁决卡</Button>}
        {card.active && card.owner_user_id === profile.user_id && profile.permissions.includes('ontology:ruling:confirm') &&
          <Button type="primary" onClick={() => setSign(true)}>签字生效</Button>}
        {canCreate && card.active && <Button onClick={() => setRecalculate(true)}>生成历史结果</Button>}
      </Space>
      <Tabs activeKey={section} onChange={setSection} items={[
        { key: 'versions', label: '签字版本', children: <>
          {history.query.isError && <Alert type="error" message={errorMessage(history.query.error)} />}
          <BusinessTable id="metricVersions" rowKey="id" rows={history.query.data?.rows ?? []} remote={history.remote}
            loading={history.query.isPending} columns={[
              { title: '版本', dataIndex: 'version' }, { title: '生效日期', dataIndex: 'effective_on' },
              { title: '口径', dataIndex: 'definition' }, { title: '签字人', dataIndex: 'confirmed_by_name' },
              { title: '操作', render: (_, row) => <Button type="link" onClick={() => setSelectedVersion(row)}>查看差异</Button> },
            ]} />
          {selectedVersion && <MetricVersionDiff version={selectedVersion} />}
        </> },
        { key: 'snapshots', label: '历史结果', children: <>
          {snapshots.query.isError && <Alert type="error" message={errorMessage(snapshots.query.error)} />}
          <BusinessTable id="metricSnapshots" rowKey="id" rows={snapshots.query.data?.rows ?? []} remote={snapshots.remote}
            loading={snapshots.query.isPending} columns={[
              { title: '业务日', dataIndex: 'business_date' },
              { title: '结果类型', render: (_, row) => row.mode === 'published' ? '日期发布' : '历史重算' },
              { title: '口径', render: (_, row) => row.result.definition },
              { title: '操作', render: (_, row) => <Button type="link" onClick={() => setSelectedSnapshot(row)}>查看结果</Button> },
            ]} />
          {selectedSnapshot && <MetricSeries series={[selectedSnapshot.result]} />}
        </> },
        { key: 'preview', label: '候选试算', disabled: !card.active, children: <>
          <ProForm<Record<string, string>> layout="inline" initialValues={recentPeriod()} submitter={{ resetButtonProps: false }}
            onFinish={async (form) => { await trial.mutateAsync(form).catch(() => undefined); }}>
            <ProFormSelect name="candidate" label="候选口径" rules={[{ required: true }]} options={card.spec.candidates
              .map((candidate) => ({ value: candidate.code, label: candidate.label }))} />
            <ProFormText name="start_on" label="开始日期" fieldProps={{ type: 'date' }} rules={[{ required: true }]} />
            <ProFormText name="end_on" label="结束日期" fieldProps={{ type: 'date' }} rules={[{ required: true }]} />
          </ProForm>
          {trial.error && <Alert type="error" message={errorMessage(trial.error)} />}
          {trial.data && <MetricSeries series={[trial.data]} />}
        </> },
      ]} />
      {edit && <GuardedDrawerForm title="编辑裁决卡" initialValues={{ name: card.name, active: card.active }}
        onClosed={() => setEdit(false)} onFinish={(form) => save(detail, form, 'PUT')}>
        <ProFormText name="name" label="裁决卡名称" rules={[{ required: true, max: 120 }]} />
        <ProFormSwitch name="active" label="启用裁决卡" />
      </GuardedDrawerForm>}
      {sign && <GuardedDrawerForm title="签字生效" onClosed={() => setSign(false)}
        onFinish={(form) => save(`${detail}/versions`, {
          ...form, expected_version: card.latest?.version ?? 0, ...(target && { first_confirmation_only: true }),
        })}>
        <ProFormSelect name="candidate" label="签字口径" rules={[{ required: true }]} options={card.spec.candidates
          .map((candidate) => ({ value: candidate.code, label: candidate.label }))} />
        <ProFormText name="effective_on" label="生效日期" fieldProps={{ type: 'date' }} rules={[{ required: true }]} />
      </GuardedDrawerForm>}
      {recalculate && <GuardedDrawerForm title="生成历史结果" onClosed={() => setRecalculate(false)}
        onFinish={async (form) => { const ok = await save(`${detail}/snapshots`, form);
          if (ok) setSection('snapshots');
          return ok;
        }}>
        <ProFormText name="business_date" label="业务日期" fieldProps={{ type: 'date' }} rules={[{ required: true }]} />
        <ProFormSelect name="version_id" label="历史重算版本" placeholder="留空使用当日生效口径发布"
          options={(history.query.data?.rows ?? []).map((row) => ({ value: row.id, label: `版本 ${row.version} · ${row.definition}` }))} />
      </GuardedDrawerForm>}
    </>}
  </Drawer>;
}
