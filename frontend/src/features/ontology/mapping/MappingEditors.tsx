import { useState } from 'react';
import { FormDrawer } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../../components/Controls';
import { batchLabel, bindingLabels, fileBatches, joinId, sameJoinPort,
  type Binding, type BusinessObject, type Draft, type Join, type JoinPath, type Source } from './types';
import type { ColumnLookup, JoinLookup, SourceColumns } from './use-source-columns';

function ColumnOptions({ lookup, selected }: {
  lookup?: ColumnLookup & Partial<JoinLookup>; selected: string;
}) {
  const reason = lookup?.pending ? '正在读取' : lookup?.error ? '无法核实'
    : lookup?.ambiguousColumns?.includes(selected) ? '来源不唯一' : '列已缺失';
  return <>
    {selected && !lookup?.columns.includes(selected) && <option value={selected} disabled>
      {selected}（{reason}）
    </option>}
    {lookup?.columns.map((column) => <option key={column} value={column}>{column}</option>)}
  </>;
}

export function BindingEditor({ object, binding, siblings, source, sources, columns, addingDetail, editable,
  singlePathLabel, declared, onDeclaration, onBind, onChoose, onDetail, onCancelDetail, onSource,
  onFields, onRemove }: {
  object: BusinessObject; binding?: Binding; siblings: Binding[]; source?: Source; sources: Source[]; columns?: ColumnLookup;
  addingDetail: boolean; editable: boolean; onBind: (table: string) => void;
  singlePathLabel?: string; declared: boolean; onDeclaration: (checked: boolean) => void;
  onChoose: (binding: Binding) => void; onDetail: () => void; onSource: (batchId?: number) => void;
  onCancelDetail: () => void;
  onFields: (fields: Record<string, string>) => void; onRemove: () => void;
}) {
  return <section className="mapping-editor" aria-label="字段绑定">
    <div className="mapping-editor-heading">
      <h2>{object.name}</h2>
      {addingDetail ? <Button onClick={onCancelDetail}>取消添加从表</Button> :
        editable && object.supports_detail && siblings.some((item) => item.kind === 'main')
        && <Button onClick={onDetail}>添加从表</Button>}
    </div>
    {siblings.length > 0 && <div className="mapping-actions">
      {siblings.map((item, index) => <Button key={index}
        aria-pressed={!addingDetail && binding === item} onClick={() => onChoose(item)}>
        <span className={`mapping-tag mapping-tag-${item.kind}`}>{bindingLabels[item.kind]}</span>
        {item.source.table_name}
        {siblings.some((other) => other !== item && other.source.table_name === item.source.table_name)
          && <small className="muted">{item.source.batch_id == null ? '整张落仓表' : `批次 ${item.source.batch_id}`}</small>}
      </Button>)}
    </div>}
    {((!binding && editable) || addingDetail) && <Field label={addingDetail ? '绑定从表' : '绑定落仓表'}>
      <select value="" onChange={(event) => { if (event.target.value) onBind(event.target.value); }}>
        <option value="">选择已落仓的表</option>
        {sources.filter((item) => addingDetail || !siblings.some((sibling) => sibling.source.table_name === item.table_name))
          .map((item) => <option key={item.table_name}>{item.table_name}</option>)}
      </select>
    </Field>}
    {!addingDetail && binding && <>
      {!source && <p role="alert">当前工作空间找不到已绑定的表 {binding.source.table_name}。</p>}
      {source && <>
        <div className="mapping-editor-heading">
          <Field label="落仓来源">
            <select disabled={!editable} value={binding.source.batch_id ?? ''}
              onChange={(event) => onSource(event.target.value ? Number(event.target.value) : undefined)}>
              <option value="">整张落仓表</option>
              {fileBatches(source).map((batch) => <option key={batch.batch_id}
                value={batch.batch_id}>{batchLabel(batch)}</option>)}
              {binding.source.batch_id && !fileBatches(source)
                .some((batch) => batch.batch_id === binding.source.batch_id)
                && <option value={binding.source.batch_id}>已失效批次 {binding.source.batch_id}</option>}
            </select>
          </Field>
          {editable && <Button disabled={!columns?.columns.length} onClick={() => {
            const matching = (object.fields ?? []).filter((field) =>
              !binding.fields[field.code] && columns?.columns.includes(field.code));
            onFields({ ...binding.fields, ...Object.fromEntries(matching.map((field) => [field.code, field.code])) });
          }}>匹配同名列</Button>}
        </div>
        {columns?.pending && <p role="status" className="muted">正在读取批次列…</p>}
        <Feedback error={columns?.error} />
        {singlePathLabel && <label>
          <input type="checkbox" disabled={!editable} checked={declared}
            onChange={(event) => onDeclaration(event.target.checked)} />
          该来源的记录均为{singlePathLabel}
        </label>}
        <div className="mapping-field-grid">
          {(object.fields ?? []).map((field) => {
            const selected = binding.fields[field.code] ?? '';
            return <Field key={field.code} label={field.name}>
              <select disabled={!editable || columns?.pending} value={selected} onChange={(event) => {
                const next = { ...binding.fields };
                if (event.target.value) next[field.code] = event.target.value;
                else delete next[field.code];
                onFields(next);
              }}>
                <option value="">未绑定</option>
                <ColumnOptions lookup={columns} selected={selected} />
              </select>
            </Field>;
          })}
        </div>
      </>}
      {editable && <Button onClick={onRemove}>解除{bindingLabels[binding.kind]}绑定</Button>}
    </>}
  </section>;
}

const blankJoin: Join = { from_table: '', from_column: '', to_table: '', to_column: '', path: null };
const joinPathLabels = { framework: '框架合同', make_to_order: '按单生产', merged: '合并生产' };
const distinctJoinHint = '手工对单需选择不同的起点和匹配列。';

function JoinPathField({ choices, path, restriction, onChange }: {
  choices: JoinPath[]; path: Join['path']; restriction?: string; onChange: (path: JoinPath | null) => void;
}) {
  return <Field label="适用路径" hint={restriction}>
    <select value={path ?? ''} onChange={(event) => onChange(choices.find((choice) => choice === event.target.value) ?? null)}>
      <option value="" disabled={Boolean(restriction)}>所有记录</option>
      {choices.map((choice) => <option key={choice} value={choice}>仅{joinPathLabels[choice]}</option>)}
    </select>
  </Field>;
}

export function ConfirmJoin({ join, choices, allowAll, onConfirm, onDismiss }: {
  join: Join; choices: JoinPath[]; allowAll: boolean; onConfirm: (join: Join) => void; onDismiss: () => void;
}) {
  const [path, setPath] = useState<Join['path']>(choices[0]);
  const restriction = allowAll ? undefined : sameJoinPort(join) ? distinctJoinHint
    : '校验所有记录时，两端的列各自需要唯一来源。';
  return <FormDrawer title="确认对单键适用路径" onDismiss={onDismiss}>
    <form className="mapping-confirm-join" onSubmit={(event) => {
      event.preventDefault();
      if (!path && !allowAll) return;
      onConfirm({ ...join, path });
    }}>
      <p>{join.from_table}.{join.from_column} → {join.to_table}.{join.to_column}</p>
      <JoinPathField choices={choices} path={path} restriction={restriction} onChange={setPath} />
      <div className="mapping-actions">
        <Button type="submit" variant="primary" disabled={!path && !allowAll}>添加对单键</Button>
        <Button data-drawer-dismiss onClick={onDismiss}>取消</Button>
      </div>
    </form>
  </FormDrawer>;
}

export function JoinEditor({ draft, sources, sourceColumns, editable, onSave, onRemove }: {
  draft: Draft; sources: Source[]; sourceColumns: SourceColumns; editable: boolean;
  onSave: (join: Join, replace?: string) => void; onRemove: (id: string) => void;
}) {
  const [form, setForm] = useState<Join>(blankJoin);
  const [editing, setEditing] = useState('');
  const columnsFor = sourceColumns.forJoin;
  const tables = sources.filter((source) =>
    draft.bindings.some((binding) => binding.source.table_name === source.table_name));
  const from = columnsFor(form.from_table);
  const to = columnsFor(form.to_table);
  const standards = sourceColumns.standardPaths(form);
  const canSubmit = form.path ? standards.includes(form.path) : sourceColumns.canJoinAll(form);
  const choices = form.path && !standards.includes(form.path) ? [...standards, form.path] : standards;

  return <section className="mapping-editor" aria-label="对单键设置">
    <h2>对单键</h2>
    {editable && <form className="mapping-join-form" onSubmit={(event) => {
      event.preventDefault();
      if (!canSubmit) return;
      onSave(form, editing);
      setEditing('');
      setForm(blankJoin);
    }}>
      {(['from', 'to'] as const).map((side) => {
        const tableKey = `${side}_table` as const;
        const columnKey = `${side}_column` as const;
        const tableLookup = side === 'from' ? from : to;
        const lookup = form.path ? sourceColumns.forScope(form, side) : tableLookup;
        const label = side === 'from' ? '起点' : '匹配';
        return <div className="mapping-join-side" key={side}>
          <Field label={`${label}表`}>
            <select value={form[tableKey]} onChange={(event) =>
              setForm({ ...form, [tableKey]: event.target.value, [columnKey]: '', path: null })} required>
              <option value="">选择表</option>
              {tables.map((item) => <option key={item.table_name}>{item.table_name}</option>)}
            </select>
          </Field>
          <Field label={`${label}列`} hint={lookup.error ?? (lookup.pending ? '正在读取批次列…'
            : !form.path && tableLookup.ambiguousColumns.length ? '手工对单需要为每一端选用来源唯一的列。' : undefined)}>
            <select disabled={!form[tableKey] || !lookup.columns.length} value={form[columnKey]} onChange={(event) =>
              setForm({ ...form, [columnKey]: event.target.value })} required>
              <option value="">选择列</option>
              <ColumnOptions lookup={lookup} selected={form[columnKey]} />
            </select>
          </Field>
        </div>;
      })}
      {choices.length > 0 && <JoinPathField choices={choices} path={form.path}
        restriction={sameJoinPort(form) ? distinctJoinHint : undefined}
        onChange={(path) => setForm({ ...form, path })} />}
      <Button type="submit" disabled={!canSubmit}>{editing ? '保存对单键' : '添加对单键'}</Button>
      {editing && <Button onClick={() => { setEditing(''); setForm(blankJoin); }}>取消</Button>}
    </form>}
    <ul className="mapping-joins">
      {draft.joins.map((join) => {
        const start = join.path ? sourceColumns.forScope(join, 'from') : columnsFor(join.from_table);
        const end = join.path ? sourceColumns.forScope(join, 'to') : columnsFor(join.to_table);
        const ambiguous = !join.path
          && (columnsFor(join.from_table).ambiguousColumns.includes(join.from_column)
            || columnsFor(join.to_table).ambiguousColumns.includes(join.to_column));
        const linked = join.path ? sourceColumns.standardPaths(join).includes(join.path)
          : start.columns.includes(join.from_column) && end.columns.includes(join.to_column);
        const missing = !start.pending && !end.pending && !start.error && !end.error
          && !linked;
        return <li key={joinId(join)}>
          <div>
            <span>{join.from_table}.{join.from_column} → {join.to_table}.{join.to_column}</span>
            {' '}<small className="mapping-tag">{join.path ? `仅${joinPathLabels[join.path]}` : '所有记录'}</small>
            {(ambiguous || missing) && <small className="mapping-pending">
              {ambiguous ? ' 来源不唯一' : ' 列已缺失'}
            </small>}
          </div>
          {editable && <div className="mapping-actions">
            <Button onClick={() => { setEditing(joinId(join)); setForm(join); }}>修改</Button>
            <Button onClick={() => { onRemove(joinId(join)); if (editing === joinId(join)) {
              setEditing(''); setForm(blankJoin);
            } }}>删除</Button>
          </div>}
        </li>;
      })}
    </ul>
  </section>;
}
