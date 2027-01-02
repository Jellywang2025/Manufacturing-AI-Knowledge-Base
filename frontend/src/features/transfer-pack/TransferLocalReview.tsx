import { Alert, Button, Card, Descriptions, Input, Pagination, Popconfirm, Select, Space, Spin, Tag } from 'antd';
import { useState } from 'react';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer } from '../../components/WorkbenchDrawer';
import type { Api } from '../../lib/api';
import { useMutation, useResource } from '../../lib/use-resource';
import { root, sections } from './api';

const paths = { ontology: '/data/mapping', metrics: '/data/metrics',
  guides: '/knowledge/rule-assets', milestones: '/fde/checklists' };
type Review = { code: string; section: keyof typeof paths; status: 'pending' | 'bound';
  bound_id: number | null; occupied_id: number | null; version: number };
type Page<Item> = { items: Item[]; total: number };
type HistoricalBinding = { section: 'guides'; code: string; version: number; target_id: number };
type Field = { code: string; name: string; kind?: string; options?: string[]; target?: string };
type Choice = { id: number; name: string; revision: string; occupied_by?: string | null; version?: number;
  fields?: Field[]; relations?: Field[]; effective_on?: string; unit?: string; formula?: string; matches?: string[] };
type Selection = Pick<Choice, 'id' | 'revision'> & { reviewVersion: number };
type Mapping = { fields: Record<string, string>; relations: Record<string, string>; candidate?: string };
type Detail = Review & { definition: { name?: string; title?: string; label?: string; unit?: string;
  object_code?: string; fields?: Field[]; relations?: Field[]; candidates?: { code: string; label: string; expression: string }[] };
  candidates: Choice[]; total: number; saved_mapping?: Mapping | null };

const pageSize = 20;
const empty = (): Mapping => ({ fields: {}, relations: {} });
const reviewPath = (item: Pick<Review, 'section' | 'code'>) =>
  root + '/local-review/' + item.section + '/' + encodeURIComponent(item.code);

export function TransferLocalReview({ api, workspaceId, revision, refresh }: {
  api: Api; workspaceId: number; revision: number; refresh: () => void;
}) {
  const [page, setPage] = useState(1);
  const [selected, choose] = useState<Review>();
  const [showRelease, setShowRelease] = useState(false);
  const result = useResource<Page<Review>>(api, root + '/local-review?limit=20&offset=' + (page - 1) * pageSize, revision);
  const rows = result.value?.items ?? [];
  // 重新读取时列表暂空。保留抽屉中的选择版本，详情返回后才能提示换版并要求重选。
  return <Card size="small" title="待补本地配置" extra={
    <Button size="small" onClick={() => setShowRelease(true)}>核对历史指导书占用</Button>
  }>
    {result.error && <Alert type="error" showIcon message={result.error} />}
    <BusinessTable<Review> id="transfer-local-review" rows={rows} rowKey={(row) => row.section + ':' + row.code}
      loading={result.pending} compact onRefresh={refresh} remote={{
        total: result.value?.total ?? 0, page, size: pageSize, fixedSize: true, onPage: setPage,
      }} columns={[
        { title: '配置段', render: (_, row) => sections[row.section] },
        { title: '便携编号', dataIndex: 'code' },
        { title: '状态', render: (_, row) => row.status === 'bound'
          ? <Tag color="green">已关联本地配置</Tag> : <Tag>{row.occupied_id ? '旧关联待复核' : '待本地补齐'}</Tag> },
        { title: '操作', render: (_, row) => <Button type="link" onClick={() => choose(row)}>核对本地配置</Button> },
      ]} />
    {selected && <ReviewDrawer key={workspaceId + ':' + selected.section + ':' + selected.code} api={api} workspaceId={workspaceId} item={selected}
      revision={revision} refresh={refresh} onClose={() => choose(undefined)} />}
    {showRelease && <ReleaseDrawer key={workspaceId} api={api} revision={revision} refresh={refresh}
      onClose={() => setShowRelease(false)} />}
  </Card>;
}

function ReleaseDrawer({ api, revision, refresh, onClose }: {
  api: Api; revision: number; refresh: () => void; onClose: () => void;
}) {
  const [page, setPage] = useState(1);
  const mutation = useMutation();
  const result = useResource<Page<HistoricalBinding>>(api,
    root + '/local-review?release_only=true&limit=' + pageSize + '&offset=' + (page - 1) * pageSize, revision);
  const rows = result.error ? [] : result.value?.items ?? [];

  async function release(row: HistoricalBinding) {
    if (result.pending || result.error) return;
    await mutation.run(async () => {
      try {
        await api(reviewPath(row) + '/binding?version=' + row.version, { method: 'DELETE' });
      } finally {
        if (rows.length === 1 && page > 1) setPage(page - 1);
        refresh();
      }
    }, '已释放历史关联');
  }

  return <WorkbenchDrawer title="历史指导书占用" onDismiss={mutation.pending ? undefined : onClose}>
    {result.error && <Alert type="error" showIcon message={result.error} />}
    {mutation.result.error && <Alert type="error" showIcon message={mutation.result.error} />}
    {mutation.result.message && <Alert type="success" showIcon message={mutation.result.message} />}
    <BusinessTable<HistoricalBinding> id="transfer-historical-bindings" rows={rows} rowKey="code" compact
      empty="当前工厂没有可释放的历史关联" loading={result.pending || mutation.pending}
      onRefresh={() => { setPage(1); refresh(); }}
      remote={{ total: result.value?.total ?? 0, page, size: pageSize, fixedSize: true, onPage: setPage }}
      columns={[
        { title: '便携编号', dataIndex: 'code' },
        { title: '本地配置 ID', dataIndex: 'target_id' },
        { title: '操作', render: (_, row) => <Popconfirm title={`确认解除对本地配置 #${row.target_id} 的历史占用？`}
          okText="确认释放" cancelText="取消" onConfirm={() => release(row)}
          disabled={result.pending || mutation.pending}>
          <Button type="link" disabled={result.pending || mutation.pending}>释放关联</Button>
        </Popconfirm> },
      ]} />
  </WorkbenchDrawer>;
}

function ReviewDrawer({ api, workspaceId, item, revision, refresh, onClose }: {
  api: Api; workspaceId: number; item: Review; revision: number; refresh: () => void; onClose: () => void;
}) {
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState('');
  const [target, setTarget] = useState<Selection>();
  const [mapping, setMapping] = useState<Mapping>(empty);
  const mutation = useMutation();
  const path = reviewPath(item);
  const query = new URLSearchParams({ limit: String(pageSize), offset: String((page - 1) * pageSize), q: search });
  const state = useResource<Detail>(api, path + '?' + query, revision, false, true);
  const detail = state.error ? undefined : state.value;
  const available = target && detail?.version === target.reviewVersion
    ? detail.candidates.find((row) => row.id === target.id && row.revision === target.revision)
    : undefined;
  const complete = Boolean(detail && available && !available.occupied_by && !state.pending && (
    item.section === 'ontology' ? (detail.definition.fields ?? []).every((field) => mapping.fields[field.code])
      && (detail.definition.relations ?? []).every((relation) => mapping.relations[relation.code])
      : item.section === 'metrics' ? Boolean(mapping.candidate) : true
  ));

  function selectTarget(id: number) {
    if (!detail || state.pending) return;
    const selected = detail.candidates.find((row) => row.id === id);
    if (!selected) return;
    setTarget({ id: selected.id, revision: selected.revision, reviewVersion: detail.version });
    const saved = detail.occupied_id === id ? detail.saved_mapping : undefined;
    setMapping(saved ? {
      fields: saved.fields, relations: saved.relations,
      candidate: selected.matches?.includes(saved.candidate ?? '') ? saved.candidate : undefined,
    } : { ...empty(), candidate: selected.matches?.length === 1 ? selected.matches[0] : undefined });
  }

  function update(axis: 'fields' | 'relations', code: string, targetCode: string) {
    setMapping((previous) => ({ ...previous, [axis]: { ...previous[axis], [code]: targetCode } }));
  }

  async function submit(method: 'PUT' | 'DELETE') {
    if (!detail || state.pending || (method === 'PUT' && (!complete || !target))) return;
    await mutation.run(async () => {
      if (method === 'DELETE') await api(path + '/binding?version=' + detail.version, { method });
      else await api(path + '/binding', { method, body: {
        target_id: target!.id, revision: target!.revision, review_version: target!.reviewVersion, ...mapping,
      } });
      setTarget(undefined);
      setMapping(empty());
      refresh();
    }, method === 'DELETE' ? '已解除旧关联' : '已关联本地配置');
  }

  return <WorkbenchDrawer title={'本地复核 · ' + sections[item.section]} size="compare"
    onDismiss={mutation.pending ? undefined : onClose}>
    <Space direction="vertical" style={{ width: '100%' }}>
      <Space wrap>
        <a href={paths[item.section] + '?workspace=' + workspaceId}>打开目标厂配置</a>
        <Button size="small" disabled={mutation.pending || state.pending} onClick={refresh}>重新读取复核状态</Button>
      </Space>
      {state.error && <Alert type="error" showIcon message={state.error} />}
      {state.pending && <Spin />}
      {detail && <>
        <Descriptions size="small" title="迁厂待补项" column={2} items={[
          { key: 'draft', label: '定义', children: detail.definition.name ?? detail.definition.label ?? detail.definition.title },
          { key: 'code', label: '便携编号', children: detail.code },
          ...(detail.definition.object_code ? [{ key: 'object', label: '业务对象', children: detail.definition.object_code }] : []),
          ...(detail.definition.unit ? [{ key: 'unit', label: '原口径单位', children: detail.definition.unit }] : []),
        ]} />
        {detail.occupied_id && <Alert type={detail.status === 'bound' ? 'info' : 'warning'} showIcon
          message={detail.status === 'bound' ? '已关联配置 #' + detail.occupied_id : '旧关联待复核 #' + detail.occupied_id}
          action={<Button size="small" disabled={mutation.pending || state.pending} onClick={() => void submit('DELETE')}>解除关联</Button>} />}
        <Input.Search aria-label="搜索目标配置" placeholder="按目标配置名称搜索" allowClear maxLength={120}
          defaultValue={search} onSearch={(value) => { setPage(1); setTarget(undefined); setSearch(value); }} />
        {!state.pending && target && !available && <Alert type="warning" showIcon message="复核单或候选已变化，请重新选择并核对" />}
        <Select aria-label="选择目标配置" placeholder="请选择本厂生效配置" value={available?.id ?? null}
          loading={state.pending} disabled={state.pending} onChange={selectTarget} style={{ width: '100%' }}
          options={detail.candidates.map((row) => ({
            value: row.id, disabled: Boolean(row.occupied_by),
            label: row.name + ' #' + row.id + (row.version ? ' · v' + row.version : '')
              + (row.occupied_by ? ' · 已被 ' + row.occupied_by + ' 关联' : ''),
          }))} />
        {detail.total > pageSize && <Pagination current={page} pageSize={pageSize} total={detail.total}
          showSizeChanger={false} onChange={(next) => { setTarget(undefined); setPage(next); }} />}
        {!state.pending && detail.total === 0 && <Alert type="info" showIcon message="当前没有符合条件的本地配置" />}
        {available && item.section === 'ontology' && (['fields', 'relations'] as const).map((axis) =>
          (detail.definition[axis] ?? []).map((entry) => <Descriptions key={entry.code} size="small" column={1}
            items={[{ key: entry.code, label: entry.name, children: <>
              <div>{[entry.code, entry.target ?? entry.kind, entry.options?.join('、')].filter(Boolean).join(' · ')}</div>
              <Select aria-label={entry.name + '的目标配置'} value={mapping[axis][entry.code]} style={{ minWidth: 240 }}
                onChange={(value) => update(axis, entry.code, value)}
                options={(available[axis] ?? []).map((option) => ({
                  value: option.code,
                  disabled: Object.entries(mapping[axis]).some(([key, assigned]) => key !== entry.code && assigned === option.code),
                  label: [option.name, option.code, option.target ?? option.kind, option.options?.join('、')].filter(Boolean).join(' · '),
                }))} />
            </> }]} />))}
        {available && item.section === 'metrics' && <>
          <div>生效日期 {available.effective_on} · {available.unit} · {available.formula}</div>
          <Select aria-label="对照便携口径" value={mapping.candidate} placeholder="确认生效口径对应的配置"
            onChange={(candidate) => setMapping((state) => ({ ...state, candidate }))}
            options={(detail.definition.candidates ?? []).filter((choice) => available.matches?.includes(choice.code))
              .map((choice) => ({ value: choice.code, label: choice.label + ' · ' + choice.expression }))} />
        </>}
        <Button type="primary" loading={mutation.pending} disabled={!complete} onClick={() => void submit('PUT')}>
          关联已就绪配置
        </Button>
        {mutation.result.error && <Alert type="error" showIcon message={mutation.result.error} />}
        {mutation.result.message && <Alert type="success" showIcon message={mutation.result.message} />}
      </>}
    </Space>
  </WorkbenchDrawer>;
}
