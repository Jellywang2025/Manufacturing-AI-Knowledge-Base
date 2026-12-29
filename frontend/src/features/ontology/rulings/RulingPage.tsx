import { BusinessTable } from '../../../components/BusinessTable';
import { useState } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import type { Profile } from '../../system/types';
import { CreateRuling } from './CreateRuling';
import { AuditLogs, History } from './RulingHistory';
import {
  canChangeRulings, confirmPermission, createPermission, methods, rulingsPath, timeLabel,
  type Card, type CardDetails, type Version,
} from './types';
import './rulings.css';

export function RulingPage({ api, profile, hasWorkspace, targetId, clearTarget }: {
  api: Api; profile: Profile; hasWorkspace: boolean; targetId?: number; clearTarget?: () => void;
}) {
  const [selected, setSelected] = useState<number>();
  const [creating, setCreating] = useState(false);
  const [revision, setRevision] = useState(0);
  const cards = useResource<Card[]>(api, hasWorkspace ? rulingsPath : null, revision);
  const canCreate = canChangeRulings(profile, createPermission);
  const shown = targetId ?? selected;
  function open(id: number) {
    if (targetId !== undefined) clearTarget?.();
    setSelected(id);
  }

  return <div className="page-stack ruling-page">
    <div className="page-heading">
      <h1>指标口径裁决</h1>
      {hasWorkspace && canCreate && !creating &&
        <Button variant="primary" onClick={() => setCreating(true)}>新建裁决卡</Button>}
    </div>
    {!hasWorkspace ? <Panel title="裁决卡"><p className="muted">请选择企业工作空间。</p></Panel>
      : <>
        {creating && <CreateRuling
          api={api} onCancel={() => setCreating(false)}
          onCreated={(card) => {
            open(card.id);
            setCreating(false);
            setRevision((value) => value + 1);
          }}
        />}
        <Panel title="裁决卡">
          <ResourceState state={cards}>{(items) => items.length ? <ul className="ruling-card-list">
            {items.map((item) => <li key={item.id}>
              <Button aria-pressed={shown === item.id} onClick={() => open(item.id)}>
                {item.name}
              </Button>
            </li>)}
          </ul> : <p className="muted">暂无裁决卡。</p>}</ResourceState>
          {cards.error && <Button onClick={() => setRevision((value) => value + 1)}>重试</Button>}
        </Panel>
        {shown !== undefined && <SelectedRuling key={`${shown}:${targetId !== undefined}`} id={shown}
          api={api} profile={profile} canCreate={canCreate} pendingOnly={targetId !== undefined} />}
      </>}
  </div>;
}

function SelectedRuling({ id, api, profile, canCreate, pendingOnly }: {
  id: number; api: Api; profile: Profile; canCreate: boolean; pendingOnly: boolean;
}) {
  const path = `${rulingsPath}/${id}`;
  const [section, setSection] = useState<'history' | 'logs'>();
  const [revision, setRevision] = useState(0);
  const detail = useResource<CardDetails>(api, path, revision, false, pendingOnly);
  const mutation = useMutation();
  const owner = detail.value?.owner.user_id === profile.user_id && canChangeRulings(profile, confirmPermission);
  const versions = useResource<Version[]>(api,
    detail.value && !detail.error && (!pendingOnly || owner) ? `${path}/versions` : null,
    mutation.revision, false, pendingOnly);
  const [editing, setEditing] = useState(false);

  return <>
    <ResourceState state={detail}>{(card) => {
      const canConfirm = profile.user_id === card.owner.user_id && canChangeRulings(profile, confirmPermission);
      if (pendingOnly && (card.id !== id || !canConfirm || versions.value?.length)) {
        return <p role="status">此裁决待办已失效</p>;
      }
      if (pendingOnly && (!versions.value || versions.error)) {
        return <ResourceState state={versions}>{() => null}</ResourceState>;
      }
      return <>
        <ComparisonView card={card} />
        <Panel title="口径版本">
          <ResourceState state={versions}>{(items) => items.length ? <div className="table-scroll"><BusinessTable id="versions" rows={items} rowKey="id" columns={[
            { title: '版本', dataIndex: 'version', render: (_, row) => `第 ${row.version} 版`, sorter: (a, b) => a.version - b.version },
            { title: '计算方法', dataIndex: 'definition', ellipsis: true },
            { title: '生效日期', dataIndex: 'effective_on' },
            { title: '确认人及时间', key: 'confirmation', render: (_, row) => <>{row.confirmed_by_name} · {timeLabel(row.confirmed_at)}</> },
          ]} /></div> : <p className="muted">等待数据所有者首次确认。</p>}</ResourceState>
          <Feedback {...mutation.result} />
          {canConfirm && (editing
            ? <form className="form-stack ruling-confirm" onSubmit={(event) => {
              event.preventDefault();
              const form = new FormData(event.currentTarget);
              void mutation.run(async () => {
                await api<Version>(`${path}/versions`, {
                  method: 'POST',
                  body: { method: form.get('method'), effective_on: form.get('date'), ...(pendingOnly && { first_confirmation_only: true }) },
                });
                setEditing(false);
              }, '口径已确认');
            }}>
              <div className="ruling-fields">
                <Field label="计算方法">
                  <select name="method" defaultValue="" required>
                    <option value="" disabled>请选择计算方法</option>
                    {Object.entries(methods).map(([method, label]) => <option key={method} value={method}>{label}</option>)}
                  </select>
                </Field>
                <Field label="生效日期"><input name="date" type="date" required /></Field>
              </div>
              <div className="form-actions">
                <Button onClick={() => setEditing(false)} disabled={mutation.pending}>取消</Button>
                <Button variant="primary" type="submit" disabled={mutation.pending}>保存口径</Button>
              </div>
            </form>
            : <div className="form-actions"><Button variant="primary" onClick={() => setEditing(true)}>
              确认口径
            </Button></div>)}
        </Panel>
        <div className="ruling-actions">
          <Button aria-pressed={section === 'history'} onClick={() => setSection('history')}>历史结果</Button>
          <Button aria-pressed={section === 'logs'} onClick={() => setSection('logs')}>数据日志</Button>
        </div>
        {section === 'history' && <History api={api} path={path} versions={versions.value ?? []} canCreate={canCreate} />}
        {section === 'logs' && <AuditLogs api={api} path={path} revision={mutation.revision} />}
      </>;
    }}</ResourceState>
    {detail.error && <div className="form-actions">
      <Button onClick={() => setRevision((value) => value + 1)}>重试</Button>
    </div>}
  </>;
}

function ComparisonView({ card }: { card: CardDetails }) {
  const { provenance } = card;
  return <Panel title="同批数字对照">
    <dl className="ruling-provenance">
      <div><dt>指标</dt><dd>{card.name}</dd></div>
      <div><dt>数据所有者</dt><dd>{card.owner.username}</dd></div>
      <div><dt>来源系统</dt><dd>{provenance.source_system}</dd></div>
      {provenance.filename && <div><dt>原文件</dt><dd>{provenance.filename}</dd></div>}
      {provenance.sheet_name && <div><dt>工作表</dt><dd>{provenance.sheet_name}</dd></div>}
      <div><dt>落仓时间</dt><dd>{timeLabel(provenance.created_at)}</dd></div>
      <div><dt>映射与来源批次</dt><dd>映射记录 {provenance.mapping_version_id} · 批次 {provenance.batch_id}</dd></div>
    </dl>
    <div className="table-scroll"><BusinessTable id="rulingComparison" rows={card.comparison} rowKey="method" columns={[
      { title: '主张部门', dataIndex: 'department_name' },
      { title: '计算方法', dataIndex: 'definition', ellipsis: true },
      { title: '对照数值', dataIndex: 'value', align: 'right', render: (_, row) => <>{row.value} {row.unit}</> },
    ]} /></div>
    <details className="ruling-documents">
      <summary>原发货单号（{card.provenance.raw_doc_nos.length}）</summary>
      <p>{card.provenance.raw_doc_nos.join('、')}</p>
    </details>
  </Panel>;
}
